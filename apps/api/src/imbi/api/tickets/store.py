"""Postgres repository for agent tasks (ADR 0020).

A change to a task and the event that records it commit in one
transaction. Each write method here does both, so nothing changes a task
without an event.

An event write increments ``tasks.last_seq`` and uses the new value as
the event ``seq``. The ``UPDATE`` locks the task row until the
transaction ends, so concurrent writers to one task get consecutive
numbers and the sequence has no gaps.

After the transaction commits, the events it wrote (and the budget
ledger rows) go to the permanent log in ClickHouse: see
:mod:`imbi.api.tickets.log`. They go after the commit, never inside
the transaction, so ClickHouse never holds an event that Postgres rolled
back. When the transaction created the ticket or changed its status,
the change hooks run next (:func:`register_change_hook`).
"""

import asyncio
import contextlib
import contextvars
import dataclasses
import datetime
import decimal
import functools
import json
import logging
import re
import typing
import uuid
from collections import abc

import psycopg
import psycopg.errors
import psycopg_pool
from psycopg import rows, sql
from psycopg.types import json as pg_json

from imbi.api import blueprint_attributes
from imbi.api.tickets import (
    announce,
    code_channel,
    handoffs,
    log,
    owners,
    prefixes,
    stages,
    wakes,
)
from imbi.api.tickets import order as backlog_order
from imbi.common import relational
from imbi.common.labels import (
    normalize_label as normalize_label,
)
from imbi.common.labels import (
    normalize_labels as normalize_labels,
)
from imbi.common.llm import resolve as llm_resolve
from imbi.common.llm import spend
from imbi.common.workflows.registry import agent as agent_step
from imbi.common.workflows.registry import report_check as check_step

type Pool = psycopg_pool.AsyncConnectionPool[
    psycopg.AsyncConnection[typing.Any]
]
type Row = dict[str, typing.Any]
type Conn = psycopg.AsyncConnection[typing.Any]

LOGGER = logging.getLogger(__name__)

SCHEMA = 'tickets'

#: The origin kinds of a child ticket, which an agent made from its own
#: ticket. Release B writes ``ticket``; older releases wrote ``task``
#: (ADR 0028). Both are read. The unique index of idempotency keys makes
#: them one kind, so pods of two releases cannot make two children for
#: one key.
CHILD_ORIGIN_KINDS = ('task', 'ticket')

#: The origin kind of the tickets of a swarm run: its planner and its
#: project runs (ADR 0029). The ticket lists hide them unless asked.
SWARM_RUN_ORIGIN = 'swarm_run'

#: The origin kinds of the tickets that a proposal of the PM agent makes
#: (ADR 0040): work of the initiative, and a hidden analysis for another
#: agent. The origin id is the id of the initiative.
PM_ORIGIN = 'pm_agent'
PM_ANALYSIS_ORIGIN = 'pm_analysis'

#: The origin kind of the ticket of an agent that reviews a change before
#: Imbi promotes it (ADR 0039). The origin id is the id of the
#: organization.
PROMOTION_REVIEW_ORIGIN = 'promotion_review'


def reopens(origin_kind: str) -> bool:
    """Return ``False`` for a ticket that never reopens: a ticket of a
    swarm run. Its project run ends at the first close; Retry, Resume,
    and Re-run make a new ticket."""
    return origin_kind != SWARM_RUN_ORIGIN


#: The outcome reason of a ticket that a lost runner stopped after the
#: runner reported an external write (``external_write_at``, ADR 0029).
EXTERNAL_WRITE_REPORTED = 'external_write_reported'

#: The outcome reason of a ticket that a lost runner stopped after
#: ``RUNNER_LOST_LIMIT`` runners left it in the middle of the work
#: (``runner_lost_count``).
RUNNER_LOST = 'runner_lost'

#: How many times a runner can leave a ``running`` ticket in one agent
#: period before :func:`requeue_chain` closes the ticket.
RUNNER_LOST_LIMIT = 5

#: The names of the unique index of idempotency keys. It keeps its ADR
#: 0020 name until a later release renames it (ADR 0028).
ORIGIN_IDEMPOTENCY_KEYS = frozenset(
    {'tasks_origin_idempotency_key', 'tickets_origin_idempotency_key'}
)

#: A change hook gets the ticket row after a transaction that created
#: the ticket, changed its status, or wrote a person's comment or a
#: custom field or label change that a workflow can start on commits,
#: and whether
#: the transaction wrote a ``trigger_outbox``, ``comment_outbox``, or
#: ``fields_outbox`` row. The secrets broker
#: releases the resolutions of a closed ticket here; the workflow
#: ``ticket_state_changed`` trigger starts its runs.
type ChangeHook = abc.Callable[[Row, bool], abc.Awaitable[None]]

#: Tells, in the transaction of a change, whether the org of the ticket
#: can start ``ticket_state_changed`` runs, so that a ``trigger_outbox``
#: row is needed. The workflow trigger registers it.
type OutboxFilter = abc.Callable[[Conn, str], abc.Awaitable[bool]]

_change_hooks: list[ChangeHook] = []
#: The change hooks that run only for a creation or a status change, not
#: for a commit that only wrote an outbox row, such as a comment on a
#: closed ticket.
_status_hooks: list[ChangeHook] = []
_outbox_filter: OutboxFilter | None = None
#: The same for ``ticket_commented`` runs and ``comment_outbox`` rows.
_comment_filter: OutboxFilter | None = None
#: The same for ``ticket_fields_changed`` runs and ``fields_outbox``
#: rows.
_fields_filter: OutboxFilter | None = None
#: The same for ``ticket_labels_changed`` runs and the ``labels`` of
#: ``fields_outbox`` rows.
_labels_filter: OutboxFilter | None = None

#: Returns an agent, by organization id and agent id, as the assignee of a
#: ticket. ``None``: it is gone or disabled.
type AgentResolver = abc.Callable[[str, str], abc.Awaitable[HandOff | None]]

_agent_resolver: AgentResolver | None = None

#: Returns the id of the team that owns all the projects of a ticket, by
#: organization id and project ids. ``None``: not one team.
type OwnerResolver = abc.Callable[[str, list[str]], abc.Awaitable[str | None]]

_owner_resolver: OwnerResolver | None = None

#: Starts the key in :data:`_agents` of the owner of some projects.
_OWNER_OF = 'owner-of:'

#: Finds the newest commit of each pull request, by :func:`url_key`.
type CommitReader = abc.Callable[[list[str]], abc.Awaitable[dict[str, str]]]

_commit_reader: CommitReader | None = None

#: The agents that the running method of the store knows; see
#: :func:`_agent`.
_agents: contextvars.ContextVar[
    dict[tuple[str, str], HandOff | str | None] | None
] = contextvars.ContextVar('agents', default=None)


class _AgentUnknown(Exception):
    """A process needs this agent. The method rolls back, finds it with
    no lock held, and runs again."""

    def __init__(self, organization_id: str, agent_id: str) -> None:
        super().__init__(agent_id)
        self.key = (organization_id, agent_id)


async def _resolve_agent(
    organization_id: str, agent_id: str
) -> HandOff | str | None:
    if agent_id.startswith(_OWNER_OF):
        if _owner_resolver is None:
            return None
        projects = agent_id.removeprefix(_OWNER_OF).split(',')
        return await _owner_resolver(organization_id, projects)
    if _agent_resolver is None:
        return None
    return await _agent_resolver(organization_id, agent_id)


#: The event types of a creation and a status change.
_CHANGE_EVENTS = frozenset({'ticket.created', 'state.changed'})


def register_change_hook(
    hook: ChangeHook, *, status_only: bool = False
) -> None:
    """Add a change hook. With ``status_only``, it runs only when the
    commit created the ticket or changed its status."""
    if hook not in _change_hooks:
        _change_hooks.append(hook)
    if status_only and hook not in _status_hooks:
        _status_hooks.append(hook)


def unregister_change_hook(hook: ChangeHook) -> None:
    """Remove a change hook."""
    if hook in _change_hooks:
        _change_hooks.remove(hook)
    if hook in _status_hooks:
        _status_hooks.remove(hook)


def register_outbox_filter(outbox_filter: OutboxFilter | None) -> None:
    """Set the outbox filter. ``None`` writes no ``trigger_outbox``
    rows."""
    global _outbox_filter
    _outbox_filter = outbox_filter


def register_comment_filter(comment_filter: OutboxFilter | None) -> None:
    """Set the comment filter. ``None`` writes no ``comment_outbox``
    rows."""
    global _comment_filter
    _comment_filter = comment_filter


def register_fields_filter(fields_filter: OutboxFilter | None) -> None:
    """Set the fields filter. ``None`` writes no ``fields_outbox``
    rows."""
    global _fields_filter
    _fields_filter = fields_filter


def register_labels_filter(labels_filter: OutboxFilter | None) -> None:
    """Set the labels filter. ``None`` writes no label changes to
    ``fields_outbox``."""
    global _labels_filter
    _labels_filter = labels_filter


def register_agent_resolver(resolver: AgentResolver | None) -> None:
    """Set how a process finds the agent that holds a stage."""
    global _agent_resolver
    _agent_resolver = resolver


def register_owner_resolver(resolver: OwnerResolver | None) -> None:
    """Set how a process finds the team that owns the projects of a
    ticket."""
    global _owner_resolver
    _owner_resolver = resolver


def register_commit_reader(reader: CommitReader | None) -> None:
    """Set how an approval finds the commits that it covers. ``None``:
    an approval covers no pull request."""
    global _commit_reader
    _commit_reader = reader


async def after_commit(
    task: Row,
    events: list[Row],
    ledger: list[Row] | None = None,
    *,
    outbox: bool = False,
) -> None:
    """Publish the events of a commit, tell the slackbot about closed
    requests, handoffs and the events of a code channel, then call every
    change hook when the events created the ticket or changed its status,
    or the commit wrote an outbox row. A status-only hook is not called
    for an outbox row alone. A hook failure is logged; the change
    stays."""
    await log.publish(task, events, ledger)
    await announce.publish_closed(task['short_id'], events)
    await handoffs.schedule(task, events)
    await code_channel.publish(task, events)
    changed = any(event['type'] in _CHANGE_EVENTS for event in events)
    if not outbox and not changed:
        return
    for hook in list(_change_hooks):
        if not changed and hook in _status_hooks:
            continue
        try:
            await hook(task, outbox)
        except Exception:  # noqa: BLE001 - the change committed already
            LOGGER.warning(
                'Change hook %s failed for ticket %s',
                getattr(hook, '__qualname__', repr(hook)),
                task['id'],
                exc_info=True,
            )


#: ``held`` is the status of a ticket that an open gating prerequisite
#: holds (ADR 0028). ``open`` and ``in_progress`` are the statuses of a
#: person ticket that is not held, blocked, or closed. ``needs_review``
#: is the status of a person ticket that an agent finished or failed, and
#: that went back to its owner (see :func:`_needs_review`).
Status = typing.Literal[
    'held',
    'queued',
    'running',
    'paused',
    'open',
    'in_progress',
    'needs_review',
    'blocked',
    'closed',
]
Control = typing.Literal['run', 'pause', 'cancel']
#: The ``outcome_reason`` that a caller gives a cancel that no person
#: started: an agent step ended, a swarm planner was not linked, a swarm
#: run was cancelled, or a swarm run stopped on an error.
CancelReason = typing.Literal[
    'step_ended',
    'planner_not_linked',
    'swarm_cancelled',
    'swarm_exit_on_error',
    'initiative_cancelled',
]
Priority = typing.Literal['low', 'normal', 'high', 'urgent']
ActorKind = typing.Literal['human', 'agent', 'subagent', 'system']
Channel = typing.Literal['web', 'slack', 'mcp', 'api', 'harness']
Outcome = agent_step.Outcome
AssigneeKind = typing.Literal['agent', 'person']
#: Who answers a request: see :attr:`NewRequest.answerer_kind`.
AnswererKind = typing.Literal['agent', 'person', 'pm']
#: The origin kind of the ticket of an agent approver: its close
#: answers the request (see :mod:`imbi.api.agent_requests`).
REQUEST_ANSWER = 'request_answer'
#: What the agent of an active ticket does now: ``working``,
#: ``subagent`` (waits on an open child ticket), ``approval`` or
#: ``person`` (waits on an open request), or ``stalled`` (running with
#: no recent heartbeat).
AgentActivity = typing.Literal[
    'working', 'subagent', 'approval', 'person', 'stalled'
]
TicketType = typing.Literal['bug', 'task', 'feature']
#: The step of the owner when a person ticket returns to them.
ReturnStep = typing.Literal['verify', 'merge']
#: The longest progress note of a person ticket.
MAX_PROGRESS_NOTE_LENGTH = 120
#: The longest label or role name, after normalization.
MAX_LABEL_LENGTH = 50

#: The most tickets that :meth:`TicketStore.add_to_initiative` finds.
MAX_MOVED = 500
#: Each no of an agent approver sends the work back, and each stage has the
#: budget of its agent. After this many, a person decides, so the cost
#: of a ticket has a limit.
MAX_AGENT_NOS = 3
#: The most times that the PM agent sends a ticket back with nothing from
#: a person on the ticket in between, for the same reason.
MAX_PM_RETURNS = 3

#: The event name of a ticket column whose name is not the event name.
_EVENT_NAMES = {'team_id': 'team'}
#: The text fields of a ticket that its agent reads when it claims it.
_TEXT_FIELDS = ('title', 'description')

#: The statuses that a person sets on a person ticket, and the statuses
#: that each one can come from (ADR 0028). ``held`` changes only by its
#: gates, and ``closed`` comes from every other status. A move to
#: ``needs_review`` sends the ticket to its person for review, as a
#: workflow does when the pull requests of the ticket wait on them.
PERSON_TRANSITIONS: dict[Status, tuple[Status, ...]] = {
    'open': ('blocked',),
    'in_progress': ('open', 'blocked', 'needs_review'),
    'needs_review': ('open', 'in_progress'),
    'blocked': ('open', 'in_progress'),
}

#: The outcomes of a person ticket (ADR 0028).
PersonOutcome = typing.Literal[
    'done_acted',
    'done_nothing_to_act_on',
    'superseded',
    'cancelled_by_human',
]

#: The outcomes that release the dependents of a gating prerequisite.
DONE_OUTCOMES: tuple[Outcome, ...] = ('done_acted', 'done_nothing_to_act_on')

#: Request ``r`` is open and has not expired.
_OPEN: typing.LiteralString = (
    "r.status = 'open' AND (r.expires_at IS NULL OR r.expires_at > NOW())"
)

#: The person who answers request ``r`` of ticket ``t`` is
#: ``%(email)s``: the person of its route, else the owner. An agent or
#: the PM agent answers the others (PRD H10).
_ANSWERS: typing.LiteralString = (
    "CASE WHEN r.answerer_kind = 'person' THEN lower(r.answerer)"
    ' WHEN r.answerer_kind IS NULL THEN lower(t.owner) END = %(email)s'
)

#: The open requests of the task ``t`` that a person can still resolve.
#: A task that is not closed and has one waits on a person (O1), also
#: when it is paused (Reply and hold).
_OPEN_REQUESTS = sql.SQL(
    'FROM tickets.requests AS r WHERE r.ticket_id = t.id AND '
    + _OPEN
    + " AND (r.answerer_kind IS NULL OR r.answerer_kind = 'person')"
)

#: The ids of the open requests that ``%(email)s`` answers, as two
#: branches, so that each one uses its index: the owner of the ticket,
#: and the person of the route.
_MY_REQUESTS: typing.LiteralString = (
    'SELECT o.id FROM tickets.requests AS o'
    ' JOIN tickets.tickets AS ot ON ot.id = o.ticket_id'
    ' WHERE ot.organization_id = %(org)s AND lower(ot.owner) = %(email)s'
    " AND ot.status <> 'closed' AND o.status = 'open'"
    ' AND o.answerer_kind IS NULL'
    ' UNION ALL SELECT p.id FROM tickets.requests AS p'
    " WHERE p.answerer_kind = 'person' AND lower(p.answerer) = %(email)s"
    " AND p.status = 'open'"
)

#: The open requests on the open tickets that ``%(email)s`` answers.
_WAITING_REQUESTS: typing.LiteralString = (
    ' FROM tickets.requests AS r'
    ' JOIN tickets.tickets AS t ON t.id = r.ticket_id'
    ' WHERE t.organization_id = %(org)s'
    " AND t.status <> 'closed' AND NOT t.hidden AND "
    + _OPEN
    + ' AND r.id IN ('
    + _MY_REQUESTS
    + ')'
)

#: The open person tickets assigned to ``%(email)s``.
_WAITING_ASSIGNED: typing.LiteralString = (
    ' FROM tickets.tickets AS t WHERE t.organization_id = %(org)s'
    " AND t.assignee_kind = 'person' AND lower(t.assignee) = %(email)s"
    " AND t.status <> 'closed' AND NOT t.hidden"
)

#: The gating prerequisites of ticket ``t`` that closed with an outcome
#: that does not release it (not in ``%(done)s``).
_FAILED_GATES: typing.LiteralString = (
    'SELECT p.short_id FROM tickets.ticket_dependencies AS d'
    ' JOIN tickets.tickets AS p ON p.organization_id = d.organization_id'
    ' AND p.id = d.prerequisite_ticket_id'
    ' WHERE d.dependent_ticket_id = t.id AND d.gates'
    " AND p.status = 'closed' AND NOT p.outcome = ANY(%(done)s)"
)

#: The held tickets of ``%(email)s`` with a failed gating prerequisite.
_WAITING_HELD: typing.LiteralString = (
    ' FROM tickets.tickets AS t WHERE t.organization_id = %(org)s'
    " AND lower(t.owner) = %(email)s AND t.status = 'held'"
    ' AND NOT t.hidden'
    ' AND EXISTS (' + _FAILED_GATES + ')'
)

#: The lists of :meth:`TicketStore.waiting`, oldest first.
_WAITING_LISTS: dict[str, typing.LiteralString] = {
    # The agent that opened a request, from its ``request.opened``
    # event; ``NULL`` when another kind of actor opened it.
    'requests': (
        'SELECT r.*, t.short_id, t.title AS ticket_title,'  # noqa: S608
        ' (SELECT e.actor_id FROM tickets.events AS e'
        " WHERE e.ticket_id = t.id AND e.type = 'request.opened'"
        " AND e.actor_kind = 'agent'"
        " AND e.payload->>'request_id' = r.id::text LIMIT 1)"
        ' AS request_agent_id'
        + _WAITING_REQUESTS
        + ' ORDER BY r.opened_at, r.id'
    ),
    'assigned': 'SELECT t.*'
    + _WAITING_ASSIGNED
    + ' ORDER BY t.created_at, t.id',
    'held': 'SELECT t.*, ARRAY('
    + _FAILED_GATES
    + ' ORDER BY p.created_at, p.id) AS failed'
    + _WAITING_HELD
    + ' ORDER BY t.created_at, t.id',
}

#: The number of items in the lists of :meth:`TicketStore.waiting`.
_WAITING_COUNT: typing.LiteralString = (
    'SELECT (SELECT count(*)'
    + _WAITING_REQUESTS
    + ') + (SELECT count(*)'
    + _WAITING_ASSIGNED
    + ') + (SELECT count(*)'
    + _WAITING_HELD
    + ') AS count'
)

#: The pull request links of the ticket ``t`` and of its descendants,
#: each exact URL once: the pull request lookup matches exact URLs.
_PR_URLS: typing.LiteralString = (
    ' ARRAY(WITH RECURSIVE down (organization_id, id) AS ('
    ' SELECT t.organization_id, t.id'
    ' UNION SELECT c.organization_id, c.id'
    ' FROM tickets.tickets AS c JOIN down'
    ' ON c.organization_id = down.organization_id'
    ' AND c.parent_id = down.id)'
    ' SELECT l.url FROM tickets.ticket_links AS l'
    ' JOIN down ON l.organization_id = down.organization_id'
    " AND l.ticket_id = down.id WHERE l.kind = 'pull_request'"
    ' GROUP BY l.url ORDER BY min(l.added_at), l.url)'
    ' AS pr_urls'
)

#: The latest report of each check of the tickets of the ``ticket`` CTE,
#: by name.
LATEST_CHECKS: typing.LiteralString = """
latest AS (
  SELECT DISTINCT ON (e.ticket_id, e.payload->>'name')
         e.ticket_id, e.seq, e.at, e.payload
    FROM tickets.events AS e
   WHERE e.ticket_id IN (SELECT id FROM ticket)
     AND e.type = 'check.reported'
   ORDER BY e.ticket_id, e.payload->>'name', e.seq DESC)
"""

#: Whether the check ``l`` of :data:`LATEST_CHECKS` counts for the
#: promotion ``p``. The check is newer than the row: not ``updated_at``,
#: which the worker sets after its last poll. The claim checks the row
#: again until the deploy is sent, so a check that failed before the last
#: claim held the row. A check with a sha is for that commit only
#: (``versioning.same_commit``). Not a check that got no result
#: (:meth:`TicketStore.expire_checks`): it does not say that the deploy is
#: bad, so it must not roll it back.
CHECK_OF_PROMOTION: typing.LiteralString = """
l.at > p.created_at
AND l.payload->>'timed_out' IS DISTINCT FROM 'true'
AND (coalesce(l.payload->>'sha', '') = ''
     OR (p.sha <> ''
         AND (starts_with(lower(p.sha), lower(l.payload->>'sha'))
              OR starts_with(lower(l.payload->>'sha'), lower(p.sha)))))
"""

#: The ``pending`` checks with no later report of the same name that
#: waited for longer than their timeout. A harness writes its payload with
#: no validation, so a timeout that is not a number is the default.
_EXPIRED_CHECKS: typing.LiteralString = """
SELECT t.organization_id, t.short_id, e.seq, e.payload
  FROM tickets.events AS e
  JOIN tickets.tickets AS t ON t.id = e.ticket_id
 WHERE e.type = 'check.reported' AND e.payload->>'verdict' = 'pending'
   AND e.at < now() - interval '1 minute' * CASE
         WHEN jsonb_typeof(e.payload->'timeout_minutes') = 'number'
         THEN LEAST(GREATEST((e.payload->>'timeout_minutes')::numeric, 1),
                    %(most)s)::float8
         ELSE %(default)s END
   AND NOT EXISTS (
       SELECT 1 FROM tickets.events AS l
        WHERE l.ticket_id = e.ticket_id AND l.type = 'check.reported'
          AND l.payload->>'name' IS NOT DISTINCT FROM e.payload->>'name'
          AND l.seq > e.seq)
"""

#: Whether the tickets of an initiative follow its stages.
_IN_FORCE: typing.LiteralString = (
    " (stages <> '[]'::jsonb AND NOT record_only)"
)

#: The ``initiative`` column of task ``t``; see :data:`READ_COLUMNS`.
_INITIATIVE: typing.LiteralString = (
    " (SELECT jsonb_build_object('key', i.key, 'name', i.name,"  # noqa: S608
    " 'level', i.level, 'roles', i.roles, 'status', i.status,"
    " 'process'," + _IN_FORCE + ')'
    ' FROM tickets.initiatives AS i'
    ' WHERE i.id = t.initiative_id) AS initiative'
)

#: The number of open tickets that depend on ticket ``t``.
DEPENDENTS: typing.LiteralString = (
    '(SELECT count(*) FROM tickets.ticket_dependencies AS d'
    ' JOIN tickets.tickets AS dt ON dt.organization_id = d.organization_id'
    ' AND dt.id = d.dependent_ticket_id'
    ' WHERE d.organization_id = t.organization_id'
    " AND d.prerequisite_ticket_id = t.id AND dt.status <> 'closed')"
)

#: The open tickets that ``%(email)s`` owns or that are assigned to
#: them as a person, with when each To do stage started for them (see
#: :meth:`TicketStore.todo`).
_TODO: typing.LiteralString = (
    'SELECT t.id, t.short_id, t.title, t.status, t.priority,'  # noqa: S608
    ' t.owner, t.assignee_kind, t.assignee, t.agent_id, t.created_at,'
    ' t.backlog_rank, t.initiative_id, t.labels, t.return_step,'
    ' t.progress_note, t.skipped_gates,'
    ' t.type, t.custom_fields, t.origin_kind, t.origin,'
    ' r.id AS request_id,'
    ' r.title AS request_title,'
    ' r.opened_at AS answer_since,'
    ' h.note AS handoff_note, h.actor_kind AS handoff_actor_kind,'
    ' h.actor_id AS handoff_by, h.at AS handoff_at,'
    " CASE WHEN t.status = 'needs_review' THEN COALESCE("
    ' (SELECT max(e.at) FROM tickets.events AS e'
    " WHERE e.ticket_id = t.id AND e.type = 'state.changed'"
    " AND e.payload->>'to' = 'needs_review'), t.updated_at)"
    ' END AS review_since,'
    " CASE WHEN t.status = 'held' AND lower(t.owner) = %(email)s THEN"
    ' (SELECT max(p.closed_at) FROM tickets.ticket_dependencies AS d'
    ' JOIN tickets.tickets AS p ON p.organization_id = d.organization_id'
    ' AND p.id = d.prerequisite_ticket_id'
    ' WHERE d.dependent_ticket_id = t.id AND d.gates'
    " AND p.status = 'closed' AND NOT p.outcome = ANY(%(done)s))"
    ' END AS held_since,'
    ' GREATEST(t.created_at, (SELECT max(e.at) FROM tickets.events AS e'
    ' WHERE e.ticket_id = t.id AND ('
    " (e.type IN ('assignee.changed', 'owner.changed')"
    " AND lower(e.payload->>'to') = %(email)s)"
    " OR (e.type = 'handed_off'"
    " AND lower(e.payload->'to'->>'assignee') = %(email)s"
    # A note to the holder (the same from and to) is no new assignment.
    " AND e.payload->'from' IS DISTINCT FROM e.payload->'to'))))"
    ' AS assigned_since,'
    + _INITIATIVE
    + ', '
    + DEPENDENTS
    + ' AS dependents,'
    + _PR_URLS
    + ','
    " ARRAY(SELECT json_build_object('id', tp.project_id,"
    " 'slug', tp.project_slug) FROM tickets.ticket_projects AS tp"
    ' WHERE tp.organization_id = t.organization_id'
    ' AND tp.ticket_id = t.id ORDER BY tp.added_at, tp.project_id)'
    ' AS projects'
    ' FROM tickets.tickets AS t'
    # The oldest open request that goes to the caller.
    ' LEFT JOIN LATERAL (SELECT r.id, r.title, r.opened_at'
    ' FROM tickets.requests AS r WHERE r.ticket_id = t.id AND '
    + _OPEN
    + ' AND '
    + _ANSWERS
    + ' ORDER BY r.opened_at, r.id LIMIT 1) AS r ON TRUE'
    # The newest event that gave the ticket to the caller, for its note:
    # a change of owner while they own it, or of assignee while it is
    # with them. A note to the holder (the same from and to) counts
    # here, unlike for assigned_since: it is the newest word on why the
    # ticket is with them.
    " LEFT JOIN LATERAL (SELECT e.payload->>'note' AS note,"
    ' e.actor_kind, e.actor_id, e.at FROM tickets.events AS e'
    ' WHERE e.ticket_id = t.id AND ('
    " (e.type = 'owner.changed' AND lower(e.payload->>'to') = %(email)s"
    ' AND lower(t.owner) = %(email)s)'
    " OR (t.assignee_kind = 'person' AND lower(t.assignee) = %(email)s"
    " AND ((e.type = 'assignee.changed'"
    " AND lower(e.payload->>'to') = %(email)s)"
    " OR (e.type = 'handed_off'"
    " AND lower(e.payload->'to'->>'assignee') = %(email)s))))"
    ' ORDER BY e.seq DESC LIMIT 1) AS h ON TRUE'
    ' WHERE t.organization_id = %(org)s'
    " AND t.status <> 'closed' AND NOT t.hidden"
    # Three branches, so that each one uses its index.
    ' AND t.id IN (SELECT o.id FROM tickets.tickets AS o'
    ' WHERE o.organization_id = %(org)s AND lower(o.owner) = %(email)s'
    " AND o.status <> 'closed'"
    ' UNION ALL SELECT a.id FROM tickets.tickets AS a'
    " WHERE a.organization_id = %(org)s AND a.assignee_kind = 'person'"
    " AND lower(a.assignee) = %(email)s AND a.status <> 'closed'"
    # A request that goes to the caller by the approval setting.
    ' UNION ALL SELECT r.ticket_id FROM tickets.requests AS r'
    " WHERE r.answerer_kind = 'person' AND lower(r.answerer) = %(email)s"
    ' AND ' + _OPEN + ')'
)


#: The inbox groups of the task list, in order.
Group = typing.Literal['input', 'running', 'paused', 'queued', 'closed']

#: The inbox group of task ``t``: ``input`` when it waits on a person
#: (blocked, needs review, or not closed with an open request), else
#: its status. A ticket that has not started (``held``, ``open``) is
#: ``queued``; a person ticket in work (``in_progress``) is ``running``.
_GROUP = sql.SQL(
    "CASE WHEN t.status IN ('blocked', 'needs_review')"
    " OR (t.status <> 'closed'"
    ' AND EXISTS (SELECT 1 {open})) THEN {input}'
    " WHEN t.status IN ('held', 'open') THEN 'queued'"
    " WHEN t.status = 'in_progress' THEN 'running'"
    ' ELSE t.status::text END'
).format(open=_OPEN_REQUESTS, input=sql.Literal('input'))

#: The order of the tasks in each inbox group: oldest block first (O2)
#: for ``input``, newest close first for ``closed``, the order of work
#: for ``queued`` (``turn``, see :mod:`.order`), else newest first.
_GROUP_ORDER: dict[str, sql.SQL] = {
    'input': sql.SQL('blocked_since ASC NULLS LAST, created_at DESC, id DESC'),
    'closed': sql.SQL('closed_at DESC NULLS LAST, id DESC'),
    'queued': sql.SQL('turn'),
}

#: How the task list groups tickets into rows. ``run``: one row per
#: unit of work (see :data:`_UNITS`).
GroupBy = typing.Literal['run']

#: The most tickets that a unit row lists; its ``truncated`` says so.
UNIT_ITEMS = 100

#: The inbox groups, most urgent first. A unit is in the most urgent
#: group of its tickets.
_GROUP_RANKS = sql.SQL(
    "ARRAY['input', 'running', 'paused', 'queued', 'closed']"
)

#: The tickets that ``{where}`` finds, each with its unit of work, and
#: the units, as the CTEs ``k`` (a ticket) and ``units`` (a unit).
#:
#: The unit of a ticket is the workflow run of the ticket or of its
#: nearest ancestor that has one (``origin.workflow_run_id``), else its
#: root ticket. ``up`` walks the parents of each ticket until it finds a
#: run, the root, or a ticket it has seen (a parent cycle, which the API
#: refuses to make). ``nested``: the parent of the ticket is in its unit
#: too. A unit is in the most urgent group of its tickets, and only the
#: tickets in that group give its sort keys and its representative row:
#: the most recently updated of them.
_UNITS = sql.SQL(
    'WITH RECURSIVE m AS ('
    ' SELECT t.id, t.parent_id, t.short_id, t.title, t.status, t.outcome,'
    ' t.outcome_reason, t.agent_id, t.assignee, t.origin, t.created_at,'
    ' t.updated_at, t.closed_at, t.cost_total, backlog.turn,'
    ' {group} AS inbox_group,'
    " CASE WHEN t.status <> 'closed' THEN"
    ' (SELECT min(r.opened_at) {open}) END AS blocked_since'
    ' FROM tickets.tickets AS t {backlog} WHERE {where}),'
    ' up (ticket_id, node_id, parent_id, run_id, depth, path) AS ('
    " SELECT m.id, m.id, m.parent_id, m.origin->>'workflow_run_id', 0,"
    ' ARRAY[m.id] FROM m UNION ALL'
    ' SELECT up.ticket_id, p.id, p.parent_id,'
    " p.origin->>'workflow_run_id', up.depth + 1, up.path || p.id"
    ' FROM up JOIN tickets.tickets AS p ON p.id = up.parent_id'
    ' WHERE up.run_id IS NULL AND p.id <> ALL(up.path)),'
    ' keyed AS (SELECT DISTINCT ON (ticket_id) ticket_id, run_id,'
    " CASE WHEN run_id IS NOT NULL THEN 'run:' || run_id"
    " ELSE 'ticket:' || node_id::text END AS unit_key"
    ' FROM up ORDER BY ticket_id, depth DESC),'
    ' j AS (SELECT m.*, keyed.unit_key, keyed.run_id,'
    ' array_position({ranks}, m.inbox_group) AS rank'
    ' FROM m JOIN keyed ON keyed.ticket_id = m.id),'
    ' k AS (SELECT j.*, jp.id IS NOT NULL AS nested FROM j'
    ' LEFT JOIN j AS jp ON jp.id = j.parent_id'
    ' AND jp.unit_key = j.unit_key),'
    ' u AS (SELECT unit_key, max(run_id) AS run_id, min(rank) AS rank,'
    ' count(*) AS tickets, count(*) FILTER (WHERE nested) AS children,'
    ' sum(cost_total) AS cost_total, max(updated_at) AS last_activity_at'
    ' FROM k GROUP BY unit_key),'
    ' sort AS (SELECT k.unit_key, min(k.blocked_since) AS blocked_since,'
    ' max(k.closed_at) AS closed_at, max(k.created_at) AS created_at,'
    ' min(k.turn) AS turn,'
    ' (array_agg(k.id ORDER BY k.updated_at DESC, k.id DESC))[1]'
    ' AS rep_id FROM k JOIN u ON u.unit_key = k.unit_key'
    ' AND k.rank = u.rank GROUP BY k.unit_key),'
    ' units AS (SELECT u.*, sort.blocked_since, sort.closed_at,'
    ' sort.created_at, sort.turn, sort.rep_id,'
    ' ({ranks})[u.rank] AS inbox_group'
    ' FROM u JOIN sort ON sort.unit_key = u.unit_key)'
)

#: The order of the units in their inbox group, as :data:`_GROUP_ORDER`
#: orders tickets, on the unit values of ``x`` (a row of ``units``).
_UNIT_ORDER = sql.SQL(
    "CASE WHEN x.inbox_group = 'input' THEN x.blocked_since END"
    ' ASC NULLS LAST,'
    " CASE WHEN x.inbox_group = 'closed' THEN x.closed_at END"
    ' DESC NULLS LAST,'
    " CASE WHEN x.inbox_group = 'queued' THEN x.turn END"
    ' ASC NULLS LAST,'
    " CASE WHEN x.inbox_group <> 'closed' THEN x.created_at END DESC,"
    ' x.rep_id DESC'
)

#: A run id that casts to a UUID; an origin can hold anything.
_UUID = sql.Literal(
    '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
)

#: The tickets of the unit of ``page``, oldest first, for its row.
_UNIT_ITEMS = sql.SQL(
    '(SELECT coalesce(jsonb_agg(i ORDER BY i.created_at, i.id),'
    " '[]'::jsonb) FROM (SELECT k.id, k.short_id, k.title, k.status,"
    ' k.outcome, k.outcome_reason, k.agent_id, k.assignee,'
    " k.origin->>'node_key' AS node_key, pt.short_id AS parent_short_id,"
    ' k.nested, k.created_at, k.closed_at, k.cost_total FROM k'
    ' LEFT JOIN tickets.tickets AS pt ON pt.id = k.parent_id'
    ' WHERE k.unit_key = page.unit_key ORDER BY k.created_at, k.id'
    ' LIMIT {limit}) AS i)'
).format(limit=sql.Literal(UNIT_ITEMS + 1))

#: The keys of a run payload that name what the run is about, in order.
_SUBJECT_KEYS = ('ticket_key', 'issue_key', 'subject', 'title', 'key')


def _run_subject(payload: typing.Any) -> str | None:
    """What a run is about: a known key of its payload, else its only
    string value; ``None`` when neither is there."""
    if not isinstance(payload, dict):
        return None
    values = typing.cast('dict[str, typing.Any]', payload)
    for key in _SUBJECT_KEYS:
        if isinstance(values.get(key), str) and values[key]:
            return str(values[key])
    strings = [v for v in values.values() if isinstance(v, str) and v]
    return strings[0] if len(strings) == 1 else None


def _unit_row(row: Row, child_run_subjects: bool) -> Row:
    """Move the ``unit_*`` columns of a unit row to ``row['unit']``.

    Without ``child_run_subjects``, a child run (origin kind
    ``workflow``) has no ``subject``: the parent run can put memory
    content in its payload.
    """
    items = typing.cast('list[Row]', row.pop('unit_items') or [])
    payload = row.pop('unit_run_payload')
    kind = row.pop('unit_run_origin_kind')
    if kind == 'workflow' and not child_run_subjects:
        payload = None
    row['unit'] = {
        'key': row.pop('unit_key'),
        'run_id': row.pop('unit_run_id'),
        'workflow_slug': row.pop('unit_workflow_slug'),
        'workflow_name': row.pop('unit_workflow_name'),
        'subject': _run_subject(payload),
        'tickets': row.pop('unit_tickets'),
        'children': row.pop('unit_children'),
        'cost_total': row.pop('unit_cost_total'),
        'last_activity_at': row.pop('unit_last_activity_at'),
        'items': items[:UNIT_ITEMS],
        'truncated': len(items) > UNIT_ITEMS,
    }
    return row


#: The tickets that have not started: the backlog, which a person
#: orders by rank. Their inbox group is ``queued``.
BACKLOG_STATUSES: tuple[Status, ...] = backlog_order.BACKLOG

#: The smallest gap between two ranks before :meth:`TicketStore.rank`
#: numbers the ranks again.
_MIN_RANK_GAP = 1e-9

#: The columns of task ``t`` from other tables. Every task row has them.
#: ``projects``: the projects (F13), oldest first, as a JSON list of
#: ``project_id`` and ``project_slug``. ``initiative``: the ``key``,
#: ``name``, ``level``, ``roles``, and ``status`` of the initiative, and
#: whether it has a process, or ``NULL``.
READ_COLUMNS: typing.LiteralString = (
    '(SELECT coalesce(jsonb_agg(jsonb_build_object('  # noqa: S608
    "'project_id', p.project_id, 'project_slug', p.project_slug)"
    " ORDER BY p.added_at, p.project_id), '[]'::jsonb)"
    ' FROM tickets.ticket_projects AS p'
    ' WHERE p.organization_id = t.organization_id AND p.ticket_id = t.id)'
    ' AS projects,' + _INITIATIVE
)

#: The seconds with no heartbeat after which a running agent shows as
#: stalled. The harness sends a heartbeat each 10 seconds; the sweeper
#: closes the session after ``sweeper.STALE_SESSION_SECONDS``.
STALLED_SECONDS = 60

#: What the agent of ticket ``t`` does now, for its activity icon (see
#: :data:`AgentActivity`). ``NULL`` for a person ticket and for a ticket
#: that is not active. A swarm project run is a child of its planner,
#: but the planner does not wait for it, so it is not a subagent.
_AGENT_ACTIVITY = sql.SQL(
    "CASE WHEN t.assignee_kind <> 'agent' OR t.status = 'closed' THEN NULL"
    " WHEN EXISTS (SELECT 1 {open} AND r.kind = 'approval')"
    " THEN 'approval'"
    " WHEN EXISTS (SELECT 1 {open}) THEN 'person'"
    " WHEN t.status <> 'running' THEN NULL"
    ' WHEN EXISTS (SELECT 1 FROM tickets.tickets AS c'
    ' WHERE c.organization_id = t.organization_id'
    " AND c.parent_id = t.id AND c.status <> 'closed'"
    " AND c.origin_kind <> {swarm}) THEN 'subagent'"
    ' WHEN NOT EXISTS (SELECT 1 FROM tickets.sessions AS s'
    ' WHERE s.ticket_id = t.id AND s.closed_at IS NULL'
    ' AND COALESCE(s.heartbeat_at, s.opened_at)'
    ' > NOW() - make_interval(secs => {stalled}))'
    " THEN 'stalled' ELSE 'working' END AS agent_activity"
).format(
    open=_OPEN_REQUESTS,
    stalled=sql.Literal(STALLED_SECONDS),
    swarm=sql.Literal(SWARM_RUN_ORIGIN),
)

#: For a ``running`` ticket ``t``, the time its open session opened;
#: else ``NULL``.
_RUN_STARTED_AT = sql.SQL(
    "CASE WHEN t.status = 'running' THEN"
    ' (SELECT max(s.opened_at) FROM tickets.sessions AS s'
    ' WHERE s.ticket_id = t.id AND s.closed_at IS NULL)'
    ' END AS run_started_at'
)

#: A task row with its :data:`READ_COLUMNS`. Continue it with a WHERE clause.
_SELECT_TASKS: typing.LiteralString = (
    'SELECT t.*, ' + READ_COLUMNS + ' FROM tickets.tickets AS t'  # noqa: S608
)

#: The tasks at the other end of the dependencies of a task, with the
#: link. ``this`` is the column of the task, ``other`` the other column.
_LINKED_TASKS = sql.SQL(
    'SELECT t.*, d.created_by_kind AS linked_by_kind,'
    ' d.created_by AS linked_by, d.created_at AS linked_at, d.gates'
    ' FROM tickets.ticket_dependencies AS d'
    ' JOIN tickets.tickets AS t'
    ' ON t.organization_id = d.organization_id AND t.id = d.{other}'
    ' WHERE d.organization_id = %s AND d.{this} = %s'
    ' ORDER BY d.created_at, t.id'
)

#: True when a gating prerequisite holds the ticket ``%s``: one that
#: is not closed with an outcome in ``%s`` (:data:`DONE_OUTCOMES`).
_GATED: typing.LiteralString = (
    'SELECT EXISTS (SELECT 1 FROM tickets.ticket_dependencies AS d'
    ' JOIN tickets.tickets AS p ON p.organization_id = d.organization_id'
    ' AND p.id = d.prerequisite_ticket_id'
    ' WHERE d.dependent_ticket_id = %s AND d.gates'
    " AND NOT (p.status = 'closed' AND p.outcome = ANY(%s)))"
)

#: The ticket ``%s`` and its ancestors, as ``up (id, parent_id)``.
#: UNION, not UNION ALL, so that the walk ends.
_UP: typing.LiteralString = (
    'WITH RECURSIVE up (id, parent_id) AS ('
    ' SELECT id, parent_id FROM tickets.tickets WHERE id = %s'
    ' UNION SELECT t.id, t.parent_id FROM tickets.tickets AS t'
    ' JOIN up ON t.id = up.parent_id)'
)

#: The links, in the organization ``%s``, of the ticket ``%s`` and of
#: its descendants, one row per URL from the closest ticket that has it,
#: oldest first, of the kind ``%s`` or of every kind when it is
#: ``NULL``. ``via`` is the short id of the descendant, or ``NULL`` for
#: the ticket's own link. A descendant works for the ticket, so the
#: pull requests that it opens are the ticket's too.
_LINKS: typing.LiteralString = (
    'WITH RECURSIVE down (organization_id, id, depth) AS ('
    ' SELECT organization_id, id, 0 FROM tickets.tickets'
    ' WHERE organization_id = %s AND id = %s'
    ' UNION SELECT t.organization_id, t.id, down.depth + 1'
    ' FROM tickets.tickets AS t JOIN down'
    ' ON t.organization_id = down.organization_id'
    ' AND t.parent_id = down.id),'
    " closest AS (SELECT DISTINCT ON (rtrim(lower(l.url), '/'))"
    ' l.*, CASE WHEN down.depth = 0 THEN NULL ELSE t.short_id END AS via'
    ' FROM tickets.ticket_links AS l'
    ' JOIN down ON l.organization_id = down.organization_id'
    ' AND l.ticket_id = down.id'
    ' JOIN tickets.tickets AS t ON t.organization_id = l.organization_id'
    ' AND t.id = l.ticket_id'
    ' WHERE %s::text IS NULL OR l.kind = %s'
    " ORDER BY rtrim(lower(l.url), '/'), down.depth, l.added_at)"
    ' SELECT * FROM closest ORDER BY added_at, url'
)

#: The tickets with an id in ``%s`` and their descendants, as
#: ``down (organization_id, id)``.
_DOWN: typing.LiteralString = (
    'WITH RECURSIVE down (organization_id, id) AS ('
    ' SELECT organization_id, id FROM tickets.tickets WHERE id = ANY(%s)'
    ' UNION SELECT c.organization_id, c.id FROM tickets.tickets AS c'
    ' JOIN down ON c.organization_id = down.organization_id'
    ' AND c.parent_id = down.id)'
)

#: Those that have another initiative than ``%s``, locked, with the key
#: of theirs.
_MOVING: typing.LiteralString = (
    _DOWN  # noqa: S608
    + ' SELECT t.id, (SELECT i.key FROM tickets.initiatives AS i'
    ' WHERE i.id = t.initiative_id), t.initiative_id'
    ' FROM tickets.tickets AS t'
    ' WHERE t.id IN (SELECT id FROM down)'
    ' AND t.initiative_id IS DISTINCT FROM %s::uuid'
    ' ORDER BY t.id FOR UPDATE'
)

#: A row when the ticket ``%s`` is the ticket ``%s`` or one of its
#: descendants.
_IS_ANCESTOR: typing.LiteralString = (
    _UP + ' SELECT 1 FROM up WHERE id = %s'  # noqa: S608
)

#: A row when the ticket ``%s`` waits, through gates in the
#: organization ``%s``, on the ticket ``%s``. The walk reads every gate,
#: whatever the status of its tickets: a reopen can make a closed
#: prerequisite hold again.
_GATE_PATH: typing.LiteralString = (
    'WITH RECURSIVE reach (id) AS (SELECT %s::uuid'
    ' UNION SELECT d.prerequisite_ticket_id'
    ' FROM tickets.ticket_dependencies AS d'
    ' JOIN reach ON d.dependent_ticket_id = reach.id'
    ' WHERE d.organization_id = %s AND d.gates)'
    ' SELECT 1 FROM reach WHERE id = %s LIMIT 1'
)

#: The tree of the ticket ``%s``: the short id and title of its root,
#: the number of tickets in the tree, and the number that are not
#: closed. The foreign key keeps a tree in one organization; the
#: descendant join also matches ``organization_id`` so that it can use
#: ``tickets_parent_idx``.
_TREE: typing.LiteralString = (
    _UP  # noqa: S608
    + ', down (organization_id, id, status, root_short_id, root_title) AS ('
    ' SELECT t.organization_id, t.id, t.status, t.short_id, t.title'
    ' FROM tickets.tickets AS t'
    ' JOIN up ON t.id = up.id WHERE up.parent_id IS NULL'
    ' UNION SELECT t.organization_id, t.id, t.status, down.root_short_id,'
    ' down.root_title FROM tickets.tickets AS t JOIN down'
    ' ON t.organization_id = down.organization_id AND t.parent_id = down.id)'
    ' SELECT min(root_short_id) AS root_short_id,'
    ' min(root_title) AS root_title, count(*) AS tickets,'
    " count(*) FILTER (WHERE status <> 'closed') AS open FROM down"
)

#: The chain states in which a runner holds a chain (ADR 0022); see
#: :data:`imbi.api.harness.store.PINNED`.
PINNED_CHAIN_STATES: tuple[
    typing.Literal['running', 'fencing', 'stuck'], ...
] = ('running', 'fencing', 'stuck')

#: The statuses of a ticket that has not started: a gating
#: prerequisite can still hold it.
_NOT_STARTED: tuple[Status, ...] = ('queued', 'open', 'held')

#: The status of a task with no open session, by control value.
_IDLE_STATUS: dict[Control, Status] = {
    'run': 'queued',
    'pause': 'paused',
    'cancel': 'closed',
}

#: ``outcome_reason`` of a task that a person cancels while no harness
#: session is open.
CANCELLED_WITHOUT_SESSION = 'cancelled_without_session'

#: ``outcome_reason`` of a task that a person cancels while a harness
#: session is open.
CANCELLED_WITH_SESSION = 'cancelled'

#: ``outcome_reason`` of a task that the workflow reconciler cancels
#: because its agent step ended.
STEP_ENDED: CancelReason = 'step_ended'

#: ``outcome_reason`` of a task whose initiative was cancelled.
INITIATIVE_CANCELLED: CancelReason = 'initiative_cancelled'


class TaskNotFound(LookupError):
    """No task has this short id in the organization."""


class PlacedByPerson(ValueError):
    """A person placed the task in the backlog; an agent cannot move
    it (ADR 0038)."""


class TaskClosed(ValueError):
    """The task is closed. A closed task does not change."""


class StageChanged(ValueError):
    """The ticket is not in the stage that the caller names."""


class NotApprover(ValueError):
    """The person does not hold the role that approves the stage."""


class AttemptStale(ValueError):
    """The claim of this attempt is not the claim of the current attempt
    of the chain: its lease expired and a newer attempt holds the task."""


class RolesChanged(ValueError):
    """The roles of the task are not the roles that the caller read."""


class TaskClaimed(ValueError):
    """The agent of an agent ticket claimed it: its runner has the text
    that it read, so the text does not change."""


class TaskChanged(ValueError):
    """The task changed after the caller read it: a ``check`` of
    :meth:`TicketStore.set_fields` failed under the lock."""


class TaskOpen(ValueError):
    """The task, or a task that it delegated to, is not closed."""


#: The most walks of :meth:`TicketStore.cancel_tree`. Each walk after
#: the first only finds children made while the walk before ran, so a
#: second walk almost always ends it.
_CANCEL_TREE_WALKS = 10


class CancelPending(ValueError):
    """A cancel waits for the harness; the control cannot change."""


class ConcurrencyLimit(ValueError):
    """The agent has its maximum number of open sessions."""


class SessionNotFound(LookupError):
    """The task has no session with this id."""


class SessionClosed(ValueError):
    """The session is closed."""


class EventIdConflict(ValueError):
    """An event of another task has this ``event_id``."""


class RequestNotFound(LookupError):
    """The task has no request with this id."""


class RequestNotOpen(ValueError):
    """The request is resolved or expired. ``request`` is its row."""

    def __init__(self, request: dict[str, typing.Any]) -> None:
        super().__init__(str(request['id']))
        self.request = request


class NotAnswerer(ValueError):
    """The caller cannot answer the request: it is not the agent or
    the PM agent that the request goes to, or it is the agent that did
    the work of the ticket (PRD H3, H11)."""


class DigestMismatch(ValueError):
    """The approved digests are not the digests of the request (I3)."""


class ResolutionInvalid(ValueError):
    """The resolution does not fit the kind of the request."""


class RequestKeyConflict(ValueError):
    """The request with this key binds to other digests."""


class TaskArchived(ValueError):
    """Every task in the change is archived. Its log is sealed."""


class ParentCycle(ValueError):
    """The move makes a ticket its own ancestor."""


class ParentNotFound(LookupError):
    """The parent of a new ticket is not in the organization."""


class InitiativeNotFound(LookupError):
    """The organization has no initiative with the key."""


class InitiativeClosed(ValueError):
    """The initiative is done or cancelled, so no ticket can join it."""


class FollowsParent(ValueError):
    """A ticket with a parent has the initiative of its parent."""


class OtherInitiative(ValueError):
    """The ticket is in a different initiative."""


class TooManyTickets(ValueError):
    """The filters match more than :data:`MAX_MOVED` tickets."""


class SelfDependency(ValueError):
    """A task cannot depend on itself."""


class GateCycle(ValueError):
    """The gate makes a ticket wait on itself, so no ticket in the
    cycle can start."""


class TicketStarted(ValueError):
    """The ticket has started, so a gating dependency cannot hold it."""


class TicketHeld(ValueError):
    """An open gating prerequisite holds the ticket; it cannot start."""


class WrongAssigneeKind(ValueError):
    """The change does not apply to the assignee kind of the ticket:
    control, sessions, and usage apply only to an agent ticket, and
    person statuses only to a person ticket (ADR 0028)."""


class ReopenRefused(ValueError):
    """The closed ticket cannot reopen now (ADR 0028).

    ``reason`` is ``chain_pinned`` (a runner holds the chain of the
    ticket), ``triggers_pending`` (the workflow runs of an earlier
    change have not all started), ``swarm_ticket`` (a swarm run made
    the ticket; it never reopens), or ``initiative_closed`` (its
    initiative is done or cancelled).
    """

    def __init__(self, short_id: str, reason: str) -> None:
        super().__init__(f'{short_id} cannot reopen: {reason}')
        self.reason = reason


class SessionOpen(ValueError):
    """A harness session is open on the ticket."""


class SlackChannelSet(ValueError):
    """The ticket has a different Slack code channel already."""


class SlackChannelNotConnected(ValueError):
    """The Slack channel is not the code channel of the ticket."""


class ChainNotRunning(ValueError):
    """The chain of a child ticket is claimed, but does not run."""


class ChainPinned(ValueError):
    """A runner holds the chain of the ticket (ADR 0022): it is
    ``running``, ``fencing``, or ``stuck``."""


class TransitionInvalid(ValueError):
    """A person ticket cannot move from its status to the one asked."""

    def __init__(self, short_id: str, status: str, to: str) -> None:
        super().__init__(f'{short_id} cannot move from {status} to {to}')


@dataclasses.dataclass(frozen=True)
class Actor:
    """Who caused an event, and through which channel."""

    kind: ActorKind
    id: str | None
    channel: Channel
    #: ``False``: the change does not wake the PM agent, because a
    #: proposal of the PM agent made it (ADR 0040).
    wakes_pm: bool = True


#: The actor of Imbi when it approves a request that has no approver
#: (PRD H10).
IMBI = Actor('system', 'imbi', 'api')


@dataclasses.dataclass(frozen=True)
class NewTask:
    """The values of a task that the caller sets at creation."""

    organization_id: str
    #: The agent columns are ``None`` on a person ticket.
    agent_id: str | None
    agent_version: int | None
    prompt_version: int | None
    service_account_id: str | None
    title: str
    description: str
    origin_kind: str
    origin_id: str
    origin: dict[str, typing.Any]
    idempotency_key: str | None
    owner: str
    budget: decimal.Decimal | None
    #: The ``(project_id, project_slug)`` of each project of the task.
    #: A child task (origin ``task``) gets the projects of its parent
    #: instead.
    projects: abc.Sequence[tuple[str, str]] = ()
    #: The root task of the chain of a child task. ``None`` makes the
    #: task the root of its own chain.
    chain_id: uuid.UUID | None = None
    #: The short id of the parent of a ticket whose origin is not a
    #: ticket, such as the task of a workflow agent step. It sets only
    #: ``parent_id``: the origin, the chain, and the projects stay. A
    #: child origin (``task``) takes its parent from the origin.
    parent: str | None = None
    #: The key of the initiative of the ticket. A ticket with a parent
    #: gets the initiative of its parent instead.
    initiative: str | None = None
    #: The JSON Schema of the structured output that the agent must
    #: return. ``None``: the task asks for none.
    output_schema: Row | None = None
    priority: Priority = 'normal'
    assignee_kind: AssigneeKind = 'agent'
    #: The email of the person on a person ticket.
    assignee: str | None = None
    #: The short ids of the prerequisites of the ticket, each with its
    #: ``gates`` value (ADR 0028).
    requires: abc.Sequence[tuple[str, bool]] = ()
    type: TicketType = 'task'
    due_date: datetime.date | None = None
    #: Normalized labels (:func:`normalize_labels`).
    labels: abc.Sequence[str] = ()
    #: ``{role: email}``, with normalized role names.
    roles: Row = dataclasses.field(default_factory=dict[str, typing.Any])
    #: The id of the team node of the ticket. ``None``: no team.
    team_id: str | None = None
    #: The id of the team that owns all its projects. Its key is the
    #: prefix of the ticket id when the ticket has no team. See
    #: :mod:`imbi.api.tickets.prefixes`.
    project_team_id: str | None = None
    #: The values of the custom fields, checked against the ``Ticket``
    #: blueprints (:mod:`imbi.api.tickets.custom_fields`).
    custom_fields: Row = dataclasses.field(
        default_factory=dict[str, typing.Any]
    )
    #: Only a direct link shows the ticket: an analysis ticket of the PM
    #: agent (ADR 0040).
    hidden: bool = False

    @property
    def by_swarm(self) -> bool:
        """Whether a swarm run makes the ticket."""
        return self.origin_kind == SWARM_RUN_ORIGIN

    @property
    def for_people(self) -> bool:
        """Whether a person makes the ticket for a person or for nobody
        yet. A workflow that a person started is not a person."""
        return (
            self.assignee_kind == 'person'
            and self.origin_kind == 'human'
            and 'workflow_run_id' not in self.origin
        )


LinkKind = typing.Literal['pull_request', 'reference']


@dataclasses.dataclass(frozen=True)
class Link:
    """A link of a ticket: a pull request, or a reference URL."""

    url: str
    title: str | None = None
    kind: LinkKind = 'reference'


def url_key(url: str) -> str:
    """The form of the URL of a pull request that joins the links of
    tickets and the synced pull requests."""
    return url.lower().rstrip('/')


@dataclasses.dataclass(frozen=True)
class HandOff:
    """The new assignee of a ticket in a handoff (ADR 0028).

    A person has ``assignee``; an agent has the agent columns, with the
    version of the agent now. ``budget`` is the task budget of the
    agent: it caps the budget of the ticket.
    """

    assignee_kind: AssigneeKind
    assignee: str | None = None
    agent_id: str | None = None
    agent_version: int | None = None
    prompt_version: int | None = None
    service_account_id: str | None = None
    budget: decimal.Decimal | None = None
    note: str | None = None
    #: ``False`` asks the slackbot not to send the handoff message, so
    #: that a workflow can send its own. The event keeps it.
    notify: bool = True
    #: ``verify`` or ``merge``: a done close by the new person returns
    #: the ticket to its owner for that step (see :func:`_close`).
    return_step: ReturnStep | None = None


@dataclasses.dataclass(frozen=True)
class NewEvent:
    """An event that a harness writes.

    The harness picks ``event_id``, so a batch that it sends again does
    not write its events two times.
    """

    event_id: uuid.UUID
    type: str
    payload: Row
    actor: Actor
    schema_version: int = 1
    at: datetime.datetime | None = None


@dataclasses.dataclass(frozen=True)
class Usage:
    """One model call that a harness reports.

    ``None`` for a token count means the harness did not measure it.
    ``message_id`` is the model's id for the reply; the task events of
    that reply have it too. ``cache_write_1h_tokens`` is the part of
    ``cache_write_tokens`` written with the 1-hour cache TTL.
    """

    idempotency_key: str
    model_id: str
    tokens_in: int | None
    tokens_out: int | None
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    session_id: uuid.UUID | None
    message_id: str | None = None
    cache_write_1h_tokens: int | None = None


@dataclasses.dataclass(frozen=True)
class NewRequest:
    """A feedback or approval request that a harness opens."""

    kind: typing.Literal['feedback', 'approval']
    title: str
    why: str | None
    options: list[typing.Any] | None
    artifacts: list[typing.Any] | None
    artifact_digests: list[str] | None
    expires_at: datetime.datetime | None
    session_id: uuid.UUID | None
    request_key: str | None = None
    #: The agent's response SLA. ``None``: the request never goes to a
    #: team Slack channel.
    escalate_after: datetime.timedelta | None = None
    #: What the sweeper needs to post the request to the channel.
    escalation: Row | None = None
    #: Who answers the request (PRD H10): ``person`` (``answerer`` is
    #: the email), ``agent`` (the agent id), or ``pm`` (the PM agent).
    #: ``None``: the person on the ticket.
    answerer_kind: AnswererKind | None = None
    answerer: str | None = None


#: The status of a resolved request, by kind: feedback is answered,
#: approval is approved or rejected.
ResolvedStatus = typing.Literal['answered', 'approved', 'rejected']
_RESOLVED_STATUSES: dict[str, tuple[ResolvedStatus, ...]] = {
    'feedback': ('answered',),
    'approval': ('approved', 'rejected'),
}


@dataclasses.dataclass(frozen=True)
class Resolution:
    """How a person resolves a request (I9).

    ``artifact_digests`` are the digests that the person approves. They
    must be the digests of the request (I3).
    """

    status: ResolvedStatus
    answer: str | None
    constraints: list[str] | None
    artifact_digests: list[str] | None


@dataclasses.dataclass
class _Write:
    """One write transaction on a locked task.

    ``task`` is the newest row of the task. ``events`` and ``ledger``
    collect the rows to publish after the commit.
    """

    conn: Conn
    task: Row
    events: list[Row] = dataclasses.field(default_factory=list[Row])
    ledger: list[Row] = dataclasses.field(default_factory=list[Row])
    #: Whether the transaction wrote a ``trigger_outbox``,
    #: ``comment_outbox``, or ``fields_outbox`` row.
    outbox: bool = False
    #: The writes of the dependents that a close released.
    released: list[_Write] = dataclasses.field(default_factory=list)
    #: The outcome and reason of the agent of a ticket that goes to its
    #: owner for review, for the ``trigger_outbox`` row of the change:
    #: the ticket keeps no outcome until the owner closes it.
    review: tuple[str, str | None] | None = None
    #: Whether a person wrote an event of the transaction, for the
    #: outbox rows of its changes: a change writes its event first.
    by_person: bool = False
    #: ``False`` for a ticket that a change of another ticket changes,
    #: such as a gate release: its changes stay out of ``by_person``.
    own: bool = True

    async def event(
        self, event_type: str, payload: Row, actor: Actor, **kwargs: typing.Any
    ) -> Row:
        """Write one event; see :func:`_append_event`."""
        row = await _append_event(
            self.conn, self.task['id'], event_type, payload, actor, **kwargs
        )
        self.events.append(row)
        self.by_person |= self.own and actor.kind == 'human'
        return row

    async def update(self, changes: Row) -> Row:
        """Change columns of the task and keep the new row.

        A change of the status also writes its ``trigger_outbox`` row
        (:func:`_write_outbox`).
        """
        before = self.task
        self.task = await _update_task(self.conn, self.task['id'], changes)
        if self.task['status'] != before['status']:
            self.outbox |= await _write_outbox(
                self.conn, self.task, before, self.by_person, self.review
            )
        return self.task


@dataclasses.dataclass
class _Relate:
    """One change to the relations of locked tasks.

    ``tasks`` are in lock order. An event goes to each task whose log
    is not archived; an archived task is sealed. All events of the change
    share ``operation_id``.
    """

    conn: Conn
    tasks: list[Row]
    operation_id: uuid.UUID = dataclasses.field(default_factory=uuid.uuid4)
    events: dict[uuid.UUID, list[Row]] = dataclasses.field(
        default_factory=dict[uuid.UUID, list[Row]]
    )
    #: The tasks that got a ``trigger_outbox`` row.
    outbox: set[uuid.UUID] = dataclasses.field(default_factory=set[uuid.UUID])

    async def event(
        self,
        event_type: str,
        payload: abc.Callable[[Row], Row],
        actor: Actor,
    ) -> None:
        """Write ``event_type`` on each live task, with ``payload(task)``."""
        for task in self.tasks:
            if task['log_archived_at'] is not None:
                continue
            row = await _append_event(
                self.conn,
                task['id'],
                event_type,
                {'operation_id': str(self.operation_id), **payload(task)},
                actor,
            )
            self.events.setdefault(task['id'], []).append(row)

    async def sync_gate(self, task: Row, actor: Actor) -> None:
        """Hold or release ``task`` by its gates; see :func:`_sync_gate`."""
        write = _Write(self.conn, task)
        await _sync_gate(write, actor)
        for change in (write, *write.released):
            key = change.task['id']
            self.events.setdefault(key, []).extend(change.events)
            if change.outbox:
                self.outbox.add(key)


#: The tickets that a person owns or is the person assignee of.
_INVOLVED = sql.SQL(
    "(lower(owner) = %s OR (assignee_kind = 'person'"
    ' AND lower(assignee) = %s))'
)

#: The tickets that a person owns and gave to an agent or to a
#: different person. A person ticket without an assignee is not given.
_HANDED_OFF = sql.SQL(
    "lower(owner) = %s AND (assignee_kind = 'agent' OR lower(assignee) <> %s)"
)


def _person_filters(
    conditions: list[sql.Composable],
    params: list[typing.Any],
    involved: str | None,
    handed_off_by: str | None,
) -> None:
    """Add the ``involved`` and ``handed_off_by`` conditions of
    :func:`_search_filters` to ``conditions`` and ``params``."""
    for email, condition in (
        (involved, _INVOLVED),
        (handed_off_by, _HANDED_OFF),
    ):
        if email:
            conditions.append(condition)
            params += [email.lower()] * 2


#: A ticket ``t`` that an agent of the parameter is assigned to, or
#: worked in a ticket session. Takes the agent ids two times.
_WORKED_BY = (
    '(agent_id = ANY(%s) OR EXISTS (SELECT 1 FROM tickets.sessions AS s'
    ' WHERE s.ticket_id = t.id AND s.agent_id = ANY(%s)))'
)


#: A ticket ``t`` associated with a project of the parameter.
_IN_PROJECTS = (
    'EXISTS (SELECT 1 FROM tickets.ticket_projects AS tp'
    ' WHERE tp.organization_id = t.organization_id'
    ' AND tp.ticket_id = t.id AND tp.project_id = ANY(%s))'
)


def _owner_filters(
    conditions: list[sql.Composable],
    params: list[typing.Any],
    team_ids: list[str] | None,
    initiatives: list[str] | None,
) -> None:
    """Add the team and the initiative conditions of
    :func:`_search_filters`."""
    if team_ids is not None:
        # An empty list (no team matched) finds no ticket.
        conditions.append(sql.SQL('team_id = ANY(%s)'))
        params.append(list(team_ids))
    if initiatives:
        conditions.append(
            sql.SQL(
                'initiative_id IN (SELECT i.id FROM tickets.initiatives AS i'
                ' WHERE i.organization_id = t.organization_id'
                ' AND i.key = ANY(%s))'
            )
        )
        params.append(list(initiatives))


def _search_filters(
    organization_id: str,
    statuses: list[Status] | None,
    agent_ids: list[str] | None,
    owners: list[str] | None,
    text: str | None,
    text_agent_ids: list[str] | None,
    text_project_ids: list[str] | None,
    labels: list[str] | None = None,
    team_ids: list[str] | None = None,
    custom_fields: list[blueprint_attributes.Predicate] | None = None,
    swarm_runs: bool = False,
    assignees: list[str] | None = None,
    involved: str | None = None,
    handed_off_by: str | None = None,
    worked_by: list[str] | None = None,
    initiatives: list[str] | None = None,
    project_ids: list[str] | None = None,
    hidden: bool = False,
) -> tuple[list[sql.Composable], list[typing.Any]]:
    """The ``WHERE`` conditions of :meth:`Store.search` and their
    parameters. The tickets of swarm runs are left out unless
    ``swarm_runs``. ``assignees`` matches the person who has the
    ticket: its assignee when the assignee is a person, else its owner.
    ``involved`` matches the tickets that this person owns or is the
    person assignee of. ``handed_off_by`` matches the tickets that this
    person owns and gave to an agent or to a different person.
    ``worked_by`` matches the tickets that one of these agents is
    assigned to or worked in a ticket session, so a ticket that an
    agent handed off stays in that agent's history. ``initiatives``
    are keys. ``project_ids`` matches the tickets associated with
    one of these projects. ``hidden`` finds only the hidden tickets
    instead of only the others.
    """
    # The tickets of the PM agent open only from a direct link, or with
    # ``hidden``.
    conditions: list[sql.Composable] = [
        sql.SQL('organization_id = %s'),
        sql.SQL('hidden = %s'),
    ]
    params: list[typing.Any] = [organization_id, hidden]
    if not swarm_runs:
        conditions.append(sql.SQL('origin_kind <> %s'))
        params.append(SWARM_RUN_ORIGIN)
    if statuses:
        if 'blocked' in statuses:
            conditions.append(
                sql.SQL(
                    "(status = ANY(%s) OR (status <> 'closed'"
                    ' AND EXISTS (SELECT 1 {open})))'
                ).format(open=_OPEN_REQUESTS)
            )
        else:
            conditions.append(sql.SQL('status = ANY(%s)'))
        params.append(list(statuses))
    if agent_ids:
        conditions.append(sql.SQL('agent_id = ANY(%s)'))
        params.append(list(agent_ids))
    if worked_by:
        conditions.append(sql.SQL(_WORKED_BY))
        params += [list(worked_by)] * 2
    if owners:
        conditions.append(sql.SQL('owner = ANY(%s)'))
        params.append(list(owners))
    if assignees:
        conditions.append(
            sql.SQL(
                "lower(CASE WHEN assignee_kind = 'person' THEN assignee"
                ' ELSE owner END) = ANY(%s)'
            )
        )
        params.append([a.lower() for a in assignees])
    _person_filters(conditions, params, involved, handed_off_by)
    if labels:
        conditions.append(sql.SQL('labels @> %s'))
        params.append(normalize_labels(labels))
    _owner_filters(conditions, params, team_ids, initiatives)
    if project_ids:
        conditions.append(sql.SQL(_IN_PROJECTS))
        params.append(list(project_ids))
    for field, op, values in custom_fields or ():
        if op in ('exists', 'not_exists'):
            not_ = 'NOT ' if op == 'not_exists' else ''
            conditions.append(sql.SQL(not_ + 'custom_fields ? %s'))
            params.append(field)
        elif op in ('eq', 'in'):
            conditions.append(
                sql.SQL('({})').format(
                    sql.SQL(' OR ').join(
                        [sql.SQL('custom_fields @> %s')] * len(values)
                    )
                )
            )
            params += [pg_json.Jsonb({field: v}) for v in values]
        else:
            # As the project filter: a ticket without the field does
            # not match ``ne`` or ``not_in``.
            conditions.append(
                sql.SQL('({})').format(
                    sql.SQL(' AND ').join(
                        [sql.SQL('custom_fields->%s <> %s')] * len(values)
                    )
                )
            )
            for v in values:
                params += [field, pg_json.Jsonb(v)]
    if text:
        pattern = '%' + escape_like(text) + '%'
        conditions.append(
            sql.SQL(
                '(title ILIKE %s OR short_id ILIKE %s'
                ' OR agent_id = ANY(%s) OR EXISTS (SELECT 1'
                ' FROM tickets.ticket_projects AS tp'
                ' WHERE tp.organization_id = t.organization_id'
                ' AND tp.ticket_id = t.id AND tp.project_id = ANY(%s)))'
            )
        )
        params += [
            pattern,
            pattern,
            text_agent_ids or [],
            text_project_ids or [],
        ]
    return conditions, params


def _retry_deadlock[**P, R](
    method: abc.Callable[P, abc.Awaitable[R]],
) -> abc.Callable[P, abc.Awaitable[R]]:
    """Run ``method`` again once when PostgreSQL aborts it in a deadlock,
    and when it needs an agent that it does not know (:func:`_agent`).

    A change that locks two or more tickets cannot use one lock order
    for all others: a parent move locks the child, then the parent; a
    dependency change locks the prerequisite, then the dependent; a
    ``done_*`` close locks the ticket, then its held dependents. When
    the orders cross, PostgreSQL aborts one transaction. The aborted
    transaction wrote nothing and published nothing, so it runs again
    after the other one ends.
    """

    @functools.wraps(method)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        found: dict[tuple[str, str], HandOff | str | None] = {}
        token = _agents.set(found)
        retried = False
        try:
            while True:
                try:
                    return await method(*args, **kwargs)
                except _AgentUnknown as e:
                    found[e.key] = await _resolve_agent(*e.key)
                except psycopg.errors.DeadlockDetected:
                    # ponytail: one retry covers a pair; loop if
                    # three-way deadlocks show up.
                    if retried:
                        raise
                    retried = True
                    LOGGER.warning(
                        'Deadlock in %s; retrying',
                        getattr(method, '__name__', method),
                    )
        finally:
            _agents.reset(token)

    return wrapper


async def _publish(write: _Write) -> None:
    """Publish what the write changed, after its commit."""
    await after_commit(
        write.task, write.events, write.ledger, outbox=write.outbox
    )
    for released in write.released:
        await after_commit(
            released.task, released.events, outbox=released.outbox
        )


class TicketStore:
    """Repository over the ``tickets`` schema."""

    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    @contextlib.asynccontextmanager
    async def _write(
        self,
        organization_id: str,
        short_id: str,
        *,
        closed: bool | None = False,
        advisory: str | None = None,
    ) -> abc.AsyncGenerator[_Write]:
        """Lock an open task for a change, then publish what changed.

        With ``closed``, lock a closed task instead (a reopen); with
        ``None``, lock the task in any status. With ``advisory``, take
        that advisory lock before the task row lock.

        Raises:
            TaskNotFound: No such task.
            TaskClosed: The task is closed.
            TaskOpen: ``closed`` and the task is not closed.

        """
        async with self._pool.connection() as conn:
            async with conn.transaction():
                if advisory is not None:
                    await conn.execute(
                        'SELECT pg_advisory_xact_lock(hashtext(%s))',
                        (advisory,),
                    )
                write = _Write(
                    conn,
                    await _lock_task(
                        conn, organization_id, short_id, closed=closed
                    ),
                )
                yield write
                if write.events:
                    # Event writes change ``last_seq``.
                    write.task = await _fetch_task(conn, write.task['id'])
        await _publish(write)

    async def move_legacy_projects(self) -> int:
        """Move the old single project of each task (``tasks.project_id``)
        to ``task_projects``, and clear it. Return the number of tasks.

        A task had one primary project before it had a project list. A
        second run moves nothing, so each start runs it.
        """
        async with self._pool.connection() as conn, conn.transaction():
            cursor = await conn.execute(
                'WITH moved AS (UPDATE tickets.tickets AS t'
                ' SET project_id = NULL, project_slug = NULL'
                ' FROM tickets.tickets AS o'
                ' WHERE o.id = t.id AND o.project_id IS NOT NULL'
                ' RETURNING t.organization_id, t.id, t.created_at,'
                ' o.project_id, o.project_slug)'
                ' INSERT INTO tickets.ticket_projects (organization_id,'
                ' ticket_id, project_id, project_slug, added_by_kind,'
                ' added_by, added_at)'
                ' SELECT organization_id, id, project_id,'
                " coalesce(project_slug, project_id), 'system', 'migration',"
                ' created_at FROM moved ON CONFLICT DO NOTHING'
            )
            return cursor.rowcount

    async def find_by_idempotency_key(
        self, organization_id: str, origin_kind: str, origin_id: str, key: str
    ) -> Row | None:
        """Return the task that the origin principal made with ``key``.

        A child kind matches every child kind, so a retry finds the child
        that a pod of the previous release wrote as ``task``.
        """
        kinds = (
            list(CHILD_ORIGIN_KINDS)
            if origin_kind in CHILD_ORIGIN_KINDS
            else [origin_kind]
        )
        async with self._pool.connection() as conn:
            return await _fetch_one(
                conn,
                _SELECT_TASKS
                + ' WHERE organization_id = %s AND origin_kind = ANY(%s)'
                ' AND origin_id = %s AND idempotency_key = %s',
                (organization_id, kinds, origin_id, key),
            )

    @_retry_deadlock
    async def create(
        self, task: NewTask, actor: Actor, event_payload: Row
    ) -> tuple[Row, bool]:
        """Insert ``task`` with its short id and ``ticket.created`` event.

        Return the task and ``True``. When a concurrent request made a
        task with the same idempotency key first, return that task and
        ``False``. The rollback also returns the short id to the counter.

        An agent ticket starts ``queued`` and a person ticket ``open``.
        Each prerequisite in ``task.requires`` gets ``dependency.added``
        on both tickets, as :meth:`add_dependency` writes it. An open
        gating prerequisite makes the ticket start ``held``.

        A ticket with ``task.parent`` is made under that ticket, which
        can be closed or have a cancel: the parent is a relation only.
        The parent gets ``child.created``, unless its log is archived.
        The new ticket has no descendants, so it cannot make a cycle.

        Raises:
            TaskClosed: The origin is a task that is closed or gone.
            ChainNotRunning: The chain of a child ticket is claimed,
                but does not run.
            TaskNotFound: A prerequisite is not in the organization.
            ParentNotFound: ``task.parent`` is not in the organization.
            InitiativeNotFound: ``task.initiative`` is not in the
                organization.
            InitiativeClosed: It is not active.
            stages.StageRefused: The process of the initiative does not
                permit the stage of the new ticket.

        """
        task_id = uuid.uuid4()
        linked: list[tuple[Row, list[Row]]] = []
        try:
            async with self._pool.connection() as conn, conn.transaction():
                await relational.lock_organization_shared(
                    conn, task.organization_id
                )
                parent = await _lock_parent(conn, task)
                if task.origin_kind in CHILD_ORIGIN_KINDS:
                    # The lock conflicts with the lock in delete, so a
                    # parent cannot go while its child is made. It also
                    # conflicts with the lock of a cancel: a parent with
                    # a cancel makes no more children, so cancel_tree
                    # reaches every child that the parent made.
                    cursor = await conn.execute(
                        'SELECT 1 FROM tickets.tickets WHERE id = %s::uuid'
                        " AND status <> 'closed' AND control <> 'cancel'"
                        ' FOR KEY SHARE',
                        (task.origin_id,),
                    )
                    if await cursor.fetchone() is None:
                        raise TaskClosed(task.origin_id)
                    # A fence updates the chain row, so a chain that
                    # stops while the child is made waits for the lock
                    # or refuses the child.
                    state = await _chain_state(
                        conn, {'chain_id': task.chain_id, 'id': task.origin_id}
                    )
                    if state not in (None, 'running'):
                        raise ChainNotRunning(task.chain_id)
                parent_id: uuid.UUID | str | None = (
                    task.origin_id
                    if task.origin_kind in CHILD_ORIGIN_KINDS
                    else parent['id']
                    if parent
                    else None
                )
                initiative_id, initiative = await _new_initiative(
                    conn, task, parent_id
                )
                # Locked as a close locks them, so a prerequisite that
                # closes now waits, then sees the new dependency rows.
                gates = dict(task.requires)
                prerequisites = await _lock_tasks(
                    conn, task.organization_id, sorted(gates)
                )
                status: Status = (
                    'open' if task.assignee_kind == 'person' else 'queued'
                )
                if any(
                    gates[p['short_id']] and not _done(p)
                    for p in prerequisites
                ):
                    status = 'held'
                process = await _process_for_new(conn, task, initiative_id)
                # The process sets the stage, after the insert.
                fields, stage = (
                    stages.split(task.custom_fields)
                    if process
                    else (task.custom_fields, None)
                )
                event_payload = {
                    **event_payload,
                    **({'custom_fields': fields} if process else {}),
                }
                short_id = await prefixes.next_short_id(
                    conn,
                    task,
                    initiative_id,
                    initiative,
                    child=parent_id is not None,
                )
                await conn.execute(
                    'INSERT INTO tickets.tickets (id, organization_id,'
                    ' short_id, agent_id, agent_version, prompt_version,'
                    ' service_account_id, title,'
                    ' description, origin_kind, origin_id, origin,'
                    ' idempotency_key, owner, budget, chain_id,'
                    ' output_schema, parent_id, priority,'
                    ' assignee_kind, assignee, status,'
                    ' type, due_date, labels, roles, team_id, custom_fields,'
                    ' initiative_id, hidden, platform_config_version)'
                    ' VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,'
                    ' %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,'
                    ' %s, %s, %s, %s, %s, %s, %s, %s,'
                    ' (SELECT max(version) FROM harness.platform_configs'
                    ' WHERE organization_id = %s))',
                    (
                        task_id,
                        task.organization_id,
                        short_id,
                        task.agent_id,
                        task.agent_version,
                        task.prompt_version,
                        task.service_account_id,
                        task.title,
                        task.description,
                        task.origin_kind,
                        task.origin_id,
                        pg_json.Jsonb(task.origin),
                        task.idempotency_key,
                        task.owner,
                        task.budget,
                        task.chain_id or task_id,
                        _jsonb(task.output_schema),
                        parent_id,
                        task.priority,
                        task.assignee_kind,
                        task.assignee,
                        status,
                        task.type,
                        task.due_date,
                        list(task.labels),
                        pg_json.Jsonb(task.roles),
                        task.team_id,
                        pg_json.Jsonb(fields),
                        initiative_id,
                        task.hidden,
                        task.organization_id,
                    ),
                )
                if task.origin_kind in CHILD_ORIGIN_KINDS:
                    # The parent row is locked, so its projects cannot
                    # change until this commits.
                    await conn.execute(
                        'INSERT INTO tickets.ticket_projects'
                        ' (organization_id, ticket_id, project_id,'
                        ' project_slug, added_by_kind, added_by)'
                        ' SELECT organization_id, %s, project_id,'
                        ' project_slug, %s, %s'
                        ' FROM tickets.ticket_projects'
                        ' WHERE organization_id = %s AND ticket_id = %s::uuid',
                        (
                            task_id,
                            actor.kind,
                            actor.id,
                            task.organization_id,
                            task.origin_id,
                        ),
                    )
                elif task.projects:
                    async with conn.cursor() as cursor:
                        await cursor.executemany(
                            'INSERT INTO tickets.ticket_projects'
                            ' (organization_id, ticket_id, project_id,'
                            ' project_slug, added_by_kind, added_by)'
                            ' VALUES (%s, %s, %s, %s, %s, %s)'
                            ' ON CONFLICT DO NOTHING',
                            [
                                (
                                    task.organization_id,
                                    task_id,
                                    project_id,
                                    project_slug,
                                    actor.kind,
                                    actor.id,
                                )
                                for project_id, project_slug in task.projects
                            ],
                        )
                # Only when set, so the payload of other tickets stays.
                if initiative is not None:
                    event_payload = {**event_payload, 'initiative': initiative}
                event = await _append_event(
                    conn, task_id, 'ticket.created', event_payload, actor
                )
                row = await _fetch_task(conn, task_id)
                by_person = actor.kind == 'human'
                outbox = await _write_outbox(conn, row, None, by_person)
                # A ticket made with custom fields changes each of them
                # from nothing.
                outbox |= await _write_fields_outbox(
                    conn, row, by_person, {}, row['custom_fields'] or {}
                )
                linked += await _note_child(conn, parent, row, actor)
                for prerequisite in prerequisites:
                    relate = _Relate(conn, [prerequisite, row])
                    link = await _fetch_one(
                        conn,
                        'INSERT INTO tickets.ticket_dependencies'
                        ' (organization_id, dependent_ticket_id,'
                        ' prerequisite_ticket_id, created_by_kind,'
                        ' created_by, gates) VALUES (%s, %s, %s, %s, %s, %s)'
                        ' RETURNING *',
                        (
                            task.organization_id,
                            task_id,
                            prerequisite['id'],
                            actor.kind,
                            actor.id,
                            gates[prerequisite['short_id']],
                        ),
                    )
                    if link is None:  # pragma: no cover - RETURNING
                        raise RuntimeError('dependency insert returned no row')
                    await relate.event(
                        'dependency.added',
                        _dependency_payload(relate, link),
                        actor,
                    )
                    # The publish reads no column that the events change.
                    linked += [
                        (t, relate.events[t['id']])
                        for t in relate.tasks
                        if t['id'] in relate.events
                    ]
                write = _Write(
                    conn, row, [event], by_person=by_person, outbox=outbox
                )
                if process is not None:
                    await _start(write, process, stage, actor)
                if prerequisites or process is not None:
                    write.task = await _fetch_task(conn, task_id)
        except (
            psycopg.errors.UniqueViolation,
            InitiativeClosed,
            TaskClosed,
        ) as err:
            # While this request waits, one with the same key can make the
            # task, and then the initiative can close.
            existing = await self._made_before(task, err)
            if existing is None:
                raise
            return existing, False
        await _publish(write)
        for ticket, events in linked:
            await log.publish(ticket, events)
        return write.task, True

    async def _made_before(self, task: NewTask, err: Exception) -> Row | None:
        """Return the task that has the idempotency key of ``task``, when
        ``err`` can come from a second create with that key."""
        if task.idempotency_key is None or (
            isinstance(err, psycopg.errors.UniqueViolation)
            and err.diag.constraint_name not in ORIGIN_IDEMPOTENCY_KEYS
        ):
            return None
        return await self.find_by_idempotency_key(
            task.organization_id,
            task.origin_kind,
            task.origin_id,
            task.idempotency_key,
        )

    async def get(self, organization_id: str, short_id: str) -> Row | None:
        """Return the task with ``short_id`` in the organization."""
        async with self._pool.connection() as conn:
            return await _fetch_one(
                conn,
                _SELECT_TASKS
                + ' WHERE organization_id = %s AND short_id = %s',
                (organization_id, short_id),
            )

    async def agent_activity(self, task_id: uuid.UUID) -> str | None:
        """Return what the agent of the task does now (see
        :data:`AgentActivity`); ``None`` when it is not active."""
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                sql.SQL(
                    'SELECT {activity} FROM tickets.tickets AS t'
                    ' WHERE t.id = %s'
                ).format(activity=_AGENT_ACTIVITY),
                (task_id,),
            )
            found = await cursor.fetchone()
        return found[0] if found else None

    async def chain_root(self, task: Row) -> Row | None:
        """Return the root task of the chain of ``task`` (ADR 0022)."""
        chain_id = task['chain_id'] or task['id']
        if chain_id == task['id']:
            return task
        async with self._pool.connection() as conn:
            return await _fetch_one(
                conn, _SELECT_TASKS + ' WHERE t.id = %s', (chain_id,)
            )

    async def search(
        self,
        organization_id: str,
        *,
        statuses: list[Status] | None = None,
        agent_ids: list[str] | None = None,
        owners: list[str] | None = None,
        text: str | None = None,
        text_agent_ids: list[str] | None = None,
        text_project_ids: list[str] | None = None,
        labels: list[str] | None = None,
        team_ids: list[str] | None = None,
        custom_fields: list[blueprint_attributes.Predicate] | None = None,
        swarm_runs: bool = False,
        group: Group | None = None,
        before: tuple[datetime.datetime, uuid.UUID] | None = None,
        offset: int = 0,
        limit: int = 50,
        group_by: GroupBy | None = None,
        assignees: list[str] | None = None,
        involved: str | None = None,
        handed_off_by: str | None = None,
        worked_by: list[str] | None = None,
        initiatives: list[str] | None = None,
        project_ids: list[str] | None = None,
        hidden: bool = False,
        child_run_subjects: bool = False,
    ) -> list[Row]:
        """Return tasks in the organization, newest first.

        ``text`` matches the title or the short id. A task also matches
        when its agent is in ``text_agent_ids`` or one of its projects is
        in ``text_project_ids``; the caller finds those in the graph.
        ``blocked`` in ``statuses`` also matches every task that waits on
        a person. ``group`` keeps the tasks of one inbox group, in the
        order of that group. ``before`` is the ``(created_at, id)``
        keyset of the last row of the previous page; ``offset`` skips
        rows. Each row also has ``blocked_since``: for a task that waits
        on a person (see :data:`_OPEN_REQUESTS`), the time its oldest
        open request opened, so the queue can sort oldest block first
        (O2); else ``None``. A ``running`` task also has
        ``run_started_at``: the time its open session opened; else
        ``None``.

        With ``group_by='run'`` each row is a unit of work (see
        :meth:`_search_units`) and ``before`` is not used. Without
        ``child_run_subjects``, a unit of a child run has no subject.
        """
        conditions, params = _search_filters(
            organization_id,
            statuses,
            agent_ids,
            owners,
            text,
            text_agent_ids,
            text_project_ids,
            labels,
            team_ids,
            custom_fields,
            swarm_runs,
            assignees,
            involved,
            handed_off_by,
            worked_by,
            initiatives,
            project_ids,
            hidden,
        )
        if group_by == 'run':
            return await self._search_units(
                organization_id,
                conditions,
                params,
                group,
                offset,
                limit,
                child_run_subjects,
            )
        if group is not None:
            conditions.append(sql.SQL('{group} = %s').format(group=_GROUP))
            params.append(group)
        if group == 'queued':
            # Implied by the group; lets the partial open-ticket
            # indexes apply.
            conditions.append(sql.SQL('status = ANY(%s)'))
            params.append(list(BACKLOG_STATUSES))
        if before is not None:
            conditions.append(sql.SQL('(created_at, id) < (%s, %s)'))
            params += list(before)
        order = _GROUP_ORDER.get(
            group or '', sql.SQL('created_at DESC, id DESC')
        )
        statement = sql.SQL(
            'SELECT t.*, ' + READ_COLUMNS + ', {activity},'  # noqa: S608
            " CASE WHEN t.status <> 'closed' THEN"
            ' (SELECT min(r.opened_at) {open}) END AS blocked_since,'
            ' {run_started_at},'
            ' (SELECT p.short_id FROM tickets.tickets AS p'
            ' WHERE p.id = t.parent_id) AS parent_short_id'
            ' FROM tickets.tickets AS t {backlog} WHERE {where}'
            ' ORDER BY {order} LIMIT %s OFFSET %s'
        ).format(
            activity=_AGENT_ACTIVITY,
            open=_OPEN_REQUESTS,
            run_started_at=_RUN_STARTED_AT,
            where=sql.SQL(' AND ').join(conditions),
            order=order,
            backlog=await self._backlog_join(organization_id)
            if group == 'queued'
            else sql.SQL(''),
        )
        params += [limit, offset]
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(statement, params)
            return await cursor.fetchall()

    async def position(
        self,
        organization_id: str,
        short_id: str,
        *,
        statuses: list[Status] | None = None,
        agent_ids: list[str] | None = None,
        owners: list[str] | None = None,
        text: str | None = None,
        text_agent_ids: list[str] | None = None,
        text_project_ids: list[str] | None = None,
        labels: list[str] | None = None,
        team_ids: list[str] | None = None,
        custom_fields: list[blueprint_attributes.Predicate] | None = None,
        swarm_runs: bool = False,
        group_by: GroupBy | None = None,
        assignees: list[str] | None = None,
        involved: str | None = None,
        handed_off_by: str | None = None,
        worked_by: list[str] | None = None,
        initiatives: list[str] | None = None,
        project_ids: list[str] | None = None,
        hidden: bool = False,
    ) -> tuple[str, int] | None:
        """Return the inbox group of the task ``short_id`` and its index
        in that group, in the order of :meth:`search` with the same
        filters; ``None`` when the filters do not find the task. With
        ``group_by='run'``, the group and index of its unit of work.
        """
        conditions, params = _search_filters(
            organization_id,
            statuses,
            agent_ids,
            owners,
            text,
            text_agent_ids,
            text_project_ids,
            labels,
            team_ids,
            custom_fields,
            swarm_runs,
            assignees,
            involved,
            handed_off_by,
            worked_by,
            initiatives,
            project_ids,
            hidden,
        )
        if group_by == 'run':
            return await self._unit_position(
                organization_id, conditions, params, short_id
            )
        statement = sql.SQL(
            'SELECT inbox_group, n FROM (SELECT t.short_id,'
            ' {group} AS inbox_group, row_number() OVER (PARTITION BY {group}'
            ' ORDER BY CASE WHEN {group} = {input} THEN {waiting} END'
            ' ASC NULLS LAST, CASE WHEN {group} = {closed} THEN t.closed_at'
            ' END DESC NULLS LAST, CASE WHEN {group} = {queued}'
            ' THEN backlog.turn END ASC NULLS LAST,'
            ' CASE WHEN {group} <> {closed}'
            ' THEN t.created_at END DESC, t.id DESC) - 1 AS n'
            ' FROM tickets.tickets AS t {backlog} WHERE {where}) AS s'
            ' WHERE short_id = %s'
        ).format(
            group=_GROUP,
            input=sql.Literal('input'),
            closed=sql.Literal('closed'),
            queued=sql.Literal('queued'),
            waiting=sql.SQL(
                "CASE WHEN t.status <> 'closed' THEN"
                ' (SELECT min(r.opened_at) {open}) END'
            ).format(open=_OPEN_REQUESTS),
            where=sql.SQL(' AND ').join(conditions),
            backlog=await self._backlog_join(organization_id),
        )
        async with self._pool.connection() as conn:
            cursor = await conn.execute(statement, [*params, short_id.upper()])
            found = await cursor.fetchone()
        return (str(found[0]), int(found[1])) if found else None

    async def count_groups(
        self,
        organization_id: str,
        *,
        statuses: list[Status] | None = None,
        agent_ids: list[str] | None = None,
        owners: list[str] | None = None,
        text: str | None = None,
        text_agent_ids: list[str] | None = None,
        text_project_ids: list[str] | None = None,
        labels: list[str] | None = None,
        team_ids: list[str] | None = None,
        custom_fields: list[blueprint_attributes.Predicate] | None = None,
        swarm_runs: bool = False,
        group_by: GroupBy | None = None,
        assignees: list[str] | None = None,
        involved: str | None = None,
        handed_off_by: str | None = None,
        worked_by: list[str] | None = None,
        initiatives: list[str] | None = None,
        project_ids: list[str] | None = None,
        hidden: bool = False,
    ) -> dict[str, int]:
        """Return the number of tasks in each inbox group that
        :meth:`search` with the same filters finds. A group with no
        tasks has no key. With ``group_by='run'``, the number of units
        of work in each group, and ``tickets``: the number of tickets
        in them.
        """
        conditions, params = _search_filters(
            organization_id,
            statuses,
            agent_ids,
            owners,
            text,
            text_agent_ids,
            text_project_ids,
            labels,
            team_ids,
            custom_fields,
            swarm_runs,
            assignees,
            involved,
            handed_off_by,
            worked_by,
            initiatives,
            project_ids,
            hidden,
        )
        if group_by == 'run':
            return await self._count_units(conditions, params)
        statement = sql.SQL(
            'SELECT {group} AS inbox_group, count(*)'
            ' FROM tickets.tickets AS t WHERE {where} GROUP BY 1'
        ).format(group=_GROUP, where=sql.SQL(' AND ').join(conditions))
        async with self._pool.connection() as conn:
            cursor = await conn.execute(statement, params)
            found = await cursor.fetchall()
        return {str(group): int(count) for group, count in found}

    async def _backlog_join(self, organization_id: str) -> sql.Composed:
        """Join ticket ``t`` with its ``turn`` in the order of work."""
        async with self._pool.connection() as conn:
            backlog = await backlog_order.Backlog.read(conn, organization_id)
        return sql.SQL(
            'LEFT JOIN (SELECT q.ticket_id, q.turn FROM ({}) AS q)'
            ' AS backlog ON backlog.ticket_id = t.id'
        ).format(backlog.query())

    async def place(
        self, task: Row
    ) -> tuple[backlog_order.Place, list[str]] | None:
        """Explain the place of the task in the order of work, with the
        short ids of the prerequisites that hold it. ``None`` when it is
        not in the backlog."""
        async with self._pool.connection() as conn:
            backlog = await backlog_order.Backlog.read(
                conn, task['organization_id']
            )
            place = await backlog.place(conn, task['id'])
            if place is None:
                return None
            cursor = await conn.execute(
                'SELECT p.short_id FROM tickets.ticket_dependencies AS d'
                ' JOIN tickets.tickets AS p'
                ' ON p.organization_id = d.organization_id'
                ' AND p.id = d.prerequisite_ticket_id'
                ' WHERE d.dependent_ticket_id = %s AND d.gates'
                " AND NOT (p.status = 'closed' AND p.outcome = ANY(%s))"
                ' ORDER BY p.created_at, p.id',
                (task['id'], list(DONE_OUTCOMES)),
            )
            return place, [row[0] for row in await cursor.fetchall()]

    @staticmethod
    def _units(
        conditions: list[sql.Composable],
        # A count needs no order.
        backlog: sql.Composable = sql.SQL(  # noqa: B008
            'CROSS JOIN (SELECT NULL::int AS turn) AS backlog'
        ),
    ) -> sql.Composed:
        return _UNITS.format(
            backlog=backlog,
            group=_GROUP,
            open=_OPEN_REQUESTS,
            where=sql.SQL(' AND ').join(conditions),
            ranks=_GROUP_RANKS,
        )

    async def _search_units(
        self,
        organization_id: str,
        conditions: list[sql.Composable],
        params: list[typing.Any],
        group: Group | None,
        offset: int,
        limit: int,
        child_run_subjects: bool,
    ) -> list[Row]:
        """Return a page of the units of work of the tickets that
        ``conditions`` find, in inbox order.

        A unit is the tickets of one workflow run with their
        descendants, or a ticket without a run and its descendants. Each
        row is the unit's representative ticket, as :meth:`search`
        returns it, with ``unit``: the run, its workflow, the totals of
        the unit, and its tickets oldest first (at most
        :data:`UNIT_ITEMS`; ``truncated`` says when there are more).
        """
        where = sql.SQL('')
        if group is not None:
            where = sql.SQL('WHERE x.inbox_group = %s')
            params = [*params, group]
        statement = sql.SQL(
            '{units}, page AS (SELECT x.*, row_number() OVER'
            ' (ORDER BY x.rank, {order}) AS n FROM units AS x {where}'
            ' ORDER BY x.rank, {order} LIMIT %s OFFSET %s)'
            ' SELECT t.*, {read_columns}, {activity},'
            " CASE WHEN t.status <> 'closed' THEN"
            ' (SELECT min(r.opened_at) {open}) END AS blocked_since,'
            ' {run_started_at}, page.unit_key, page.run_id AS unit_run_id,'
            ' page.tickets AS unit_tickets, page.children AS unit_children,'
            ' page.cost_total AS unit_cost_total,'
            ' page.last_activity_at AS unit_last_activity_at,'
            ' w.slug AS unit_workflow_slug, w.name AS unit_workflow_name,'
            ' wr.payload AS unit_run_payload,'
            ' wr.origin_kind AS unit_run_origin_kind, {items} AS unit_items'
            ' FROM page JOIN tickets.tickets AS t ON t.id = page.rep_id'
            ' LEFT JOIN workflow_runtime.runs AS wr'
            ' ON wr.organization_id = t.organization_id'
            ' AND wr.id = CASE WHEN page.run_id ~* {uuid}'
            ' THEN page.run_id::uuid END'
            ' LEFT JOIN workflows.workflows AS w ON w.id = wr.workflow_id'
            ' ORDER BY page.n'
        ).format(
            units=self._units(
                conditions, await self._backlog_join(organization_id)
            )
            if group in (None, 'queued')
            else self._units(conditions),
            order=_UNIT_ORDER,
            where=where,
            read_columns=sql.SQL(READ_COLUMNS),
            activity=_AGENT_ACTIVITY,
            open=_OPEN_REQUESTS,
            run_started_at=_RUN_STARTED_AT,
            items=_UNIT_ITEMS,
            uuid=_UUID,
        )
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(statement, [*params, limit, offset])
            return [
                _unit_row(row, child_run_subjects)
                for row in await cursor.fetchall()
            ]

    async def _count_units(
        self, conditions: list[sql.Composable], params: list[typing.Any]
    ) -> dict[str, int]:
        """Return the number of units of work in each inbox group, and
        ``tickets``: the number of tickets in all of them."""
        statement = sql.SQL(
            '{units} SELECT inbox_group, count(*), sum(tickets)'
            ' FROM units GROUP BY 1'
        ).format(units=self._units(conditions))
        async with self._pool.connection() as conn:
            cursor = await conn.execute(statement, params)
            found = await cursor.fetchall()
        counts = {str(group): int(count) for group, count, _ in found}
        counts['tickets'] = sum(int(n) for _, _, n in found)
        return counts

    async def _unit_position(
        self,
        organization_id: str,
        conditions: list[sql.Composable],
        params: list[typing.Any],
        short_id: str,
    ) -> tuple[str, int] | None:
        """Return the inbox group of the unit of work of ``short_id`` and
        the index of the unit in that group."""
        statement = sql.SQL(
            '{units}, ranked AS (SELECT x.unit_key, x.inbox_group,'
            ' row_number() OVER (PARTITION BY x.rank ORDER BY {order}) - 1'
            ' AS n FROM units AS x)'
            ' SELECT ranked.inbox_group, ranked.n FROM ranked'
            ' JOIN k ON k.unit_key = ranked.unit_key WHERE k.short_id = %s'
        ).format(
            units=self._units(
                conditions, await self._backlog_join(organization_id)
            ),
            order=_UNIT_ORDER,
        )
        async with self._pool.connection() as conn:
            cursor = await conn.execute(statement, [*params, short_id.upper()])
            found = await cursor.fetchone()
        return (str(found[0]), int(found[1])) if found else None

    async def waiting(
        self, organization_id: str, email: str, *, lists: bool = True
    ) -> Row:
        """Return what waits on the person ``email`` (ADR 0028):

        - ``requests``: the open requests on the tickets that they own
          and that are not closed, oldest first, with ``short_id`` and
          ``ticket_title`` of the ticket.
        - ``assigned``: the person tickets assigned to them that are
          not closed, oldest first.
        - ``held``: the held tickets that they own with a gating
          prerequisite that closed with an outcome that does not release
          them, oldest first, with those prerequisites in ``failed``.

        ``count`` is the number of items in the three lists. Without
        ``lists``, only ``count`` is returned, from one query: the
        navigation badge polls it. Emails match without case.
        """
        params = {
            'org': organization_id,
            'email': email.lower(),
            'done': list(DONE_OUTCOMES),
        }
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            if not lists:
                await cursor.execute(_WAITING_COUNT, params)
                row = await cursor.fetchone()
                return {'count': int(row['count']) if row else 0}
            found: Row = {}
            for key, query in _WAITING_LISTS.items():
                await cursor.execute(query, params)
                found[key] = await cursor.fetchall()
        return {'count': sum(map(len, found.values())), **found}

    async def todo(self, organization_id: str, email: str) -> list[Row]:
        """Return the open tickets that the person ``email`` owns or that
        are assigned to them, for the To do list. Each row has when each
        stage started for them, or ``NULL``: ``answer_since`` (the
        oldest open request, on a ticket that they own),
        ``review_since`` (the last change to ``needs_review``),
        ``held_since`` (the last close of a gating prerequisite that
        does not release a held ticket that they own), and
        ``assigned_since`` (the creation, or the last time it was given
        to them). ``dependents`` counts the open tickets that depend on
        it. ``pr_urls`` and ``projects`` are its pull request links and
        its projects. ``type`` and ``custom_fields`` give its summary
        fields. ``initiative`` is as in :data:`READ_COLUMNS`. Emails
        match without case.
        """
        params = {
            'org': organization_id,
            'email': email.lower(),
            'done': list(DONE_OUTCOMES),
        }
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(_TODO, params)
            return await cursor.fetchall()

    async def work_next(
        self,
        organization_id: str,
        email: str,
        team_ids: list[str],
        parked_label: str,
    ) -> Row | None:
        """The first ticket in the order of work that the person can
        start: an open person ticket that is theirs, or that has no
        assignee and is of one of their teams or of no team.

        A ticket that waits on a decision is not ready: one that is
        parked, came back to its owner, or is in no initiative and has no
        rank (the go or no-go decision of its owner).
        """
        async with self._pool.connection() as conn:
            backlog = await backlog_order.Backlog.read(
                conn, organization_id, people_only=True
            )
            async with conn.cursor(row_factory=rows.dict_row) as cursor:
                await cursor.execute(
                    sql.SQL(
                        'SELECT t.*, '  # noqa: S608
                        + READ_COLUMNS
                        + ' FROM ({backlog}) AS q'
                        ' JOIN tickets.tickets AS t ON t.id = q.ticket_id'
                        " WHERE t.status = 'open'"
                        ' AND (lower(t.assignee) = {email}'
                        ' OR (t.assignee IS NULL AND (t.team_id IS NULL'
                        ' OR t.team_id = ANY({teams}))))'
                        ' AND (t.initiative_id IS NOT NULL'
                        ' OR t.backlog_rank IS NOT NULL)'
                        ' AND NOT {parked} = ANY(t.labels)'
                        ' AND NOT (t.return_step IS NOT NULL'
                        ' AND t.assignee IS NOT DISTINCT FROM t.owner)'
                        ' ORDER BY q.turn LIMIT 1'
                    ).format(
                        backlog=backlog.query(),
                        email=sql.Literal(email.lower()),
                        teams=sql.Literal(team_ids),
                        parked=sql.Literal(parked_label),
                    )
                )
                return await cursor.fetchone()

    async def events(
        self, task_id: uuid.UUID, after_seq: int, limit: int
    ) -> list[Row]:
        """Return the events of a task after ``after_seq``, by seq."""
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(
                'SELECT * FROM tickets.events'
                ' WHERE ticket_id = %s AND seq > %s ORDER BY seq LIMIT %s',
                (task_id, after_seq, limit),
            )
            return await cursor.fetchall()

    async def read_log(
        self, task: Row, after_seq: int, limit: int
    ) -> list[Row]:
        """Return events of a task with ``seq`` after ``after_seq``.

        An archived log comes from ClickHouse. A task that was reopened
        after an archive has the events up to ``archived_seq`` in
        ClickHouse and the later events in Postgres (ADR 0028).
        """
        if task['log_archived_at'] is not None:
            return await log.archived_events(task, after_seq, limit)
        archived_seq = task['archived_seq'] or 0
        events: list[Row] = []
        if after_seq < archived_seq:
            events = await log.archived_events(
                task, after_seq, limit, archived_seq
            )
            if len(events) == limit:
                return events
            after_seq = archived_seq
        return events + await self.events(
            task['id'], after_seq, limit - len(events)
        )

    async def last_agent_turn(self, task: Row) -> str | None:
        """Return the body of the newest ``text`` turn of the agent.

        A ``thinking`` or ``warning`` turn is never returned. It reads
        ClickHouse when the log of the task is archived, or when
        Postgres has no turn and an earlier log is archived. ``None``
        when the agent wrote no text turn.
        """
        if task['log_archived_at'] is not None:
            return await log.last_archived_agent_turn(task)
        # One statement reads the archive state and the turn from the same
        # snapshot, so an archive that commits after the caller read
        # ``task`` cannot hide the turn.
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT t.log_archived_at IS NOT NULL,'
                " (SELECT e.payload->>'body' FROM tickets.events AS e"
                "   WHERE e.ticket_id = t.id AND e.type = 'turn'"
                "   AND e.actor_kind = 'agent'"
                # A turn with no kind is text (an older client).
                "   AND COALESCE(e.payload->>'kind', 'text') = 'text'"
                '   ORDER BY e.seq DESC LIMIT 1)'
                ' FROM tickets.tickets AS t WHERE t.id = %s',
                (task['id'],),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        archived, body = row
        if archived or (body is None and task['archived_seq']):
            return await log.last_archived_agent_turn(task)
        return None if body is None else str(body)

    async def pending_triggers(self) -> list[Row]:
        """Return the tickets that have a ``trigger_outbox``,
        ``comment_outbox``, or ``fields_outbox`` row."""
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(
                _SELECT_TASKS  # noqa: S608 - constant SQL
                + ' WHERE t.id IN'
                ' (SELECT ticket_id FROM tickets.trigger_outbox'
                ' UNION SELECT ticket_id FROM tickets.comment_outbox'
                ' UNION SELECT ticket_id FROM tickets.fields_outbox)'
            )
            return await cursor.fetchall()

    async def state_changes(self, task_id: uuid.UUID) -> list[Row]:
        """Return the ``trigger_outbox`` rows of a ticket, oldest first."""
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(
                'SELECT * FROM tickets.trigger_outbox WHERE ticket_id = %s'
                ' ORDER BY created_at, id',
                (task_id,),
            )
            return await cursor.fetchall()

    async def comments(self, task_id: uuid.UUID) -> list[Row]:
        """Return the ``comment_outbox`` rows of a ticket, oldest
        first."""
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(
                'SELECT * FROM tickets.comment_outbox WHERE ticket_id = %s'
                ' ORDER BY created_at, id',
                (task_id,),
            )
            return await cursor.fetchall()

    async def field_changes(self, task_id: uuid.UUID) -> list[Row]:
        """Return the ``fields_outbox`` rows of a ticket, oldest
        first."""
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(
                'SELECT * FROM tickets.fields_outbox WHERE ticket_id = %s'
                ' ORDER BY created_at, id',
                (task_id,),
            )
            return await cursor.fetchall()

    async def field_changes_started(self, change_ids: list[uuid.UUID]) -> None:
        """Delete ``fields_outbox`` rows."""
        if not change_ids:
            return
        async with self._pool.connection() as conn:
            await conn.execute(
                'DELETE FROM tickets.fields_outbox WHERE id = ANY(%s)',
                (change_ids,),
            )

    async def comments_started(self, comment_ids: list[uuid.UUID]) -> None:
        """Delete ``comment_outbox`` rows."""
        if not comment_ids:
            return
        async with self._pool.connection() as conn:
            await conn.execute(
                'DELETE FROM tickets.comment_outbox WHERE id = ANY(%s)',
                (comment_ids,),
            )

    async def triggers_started(self, change_ids: list[uuid.UUID]) -> None:
        """Delete ``trigger_outbox`` rows."""
        if not change_ids:
            return
        async with self._pool.connection() as conn:
            await conn.execute(
                'DELETE FROM tickets.trigger_outbox WHERE id = ANY(%s)',
                (change_ids,),
            )

    async def unarchived(self) -> list[Row]:
        """Return the tasks whose log is not archived, by organization.

        Each row also has ``ledger_count``, its number of ledger rows.
        """
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(
                'SELECT t.*, ' + READ_COLUMNS + ','  # noqa: S608
                ' (SELECT count(*) FROM tickets.budget_ledger'
                ' AS l WHERE l.ticket_id = t.id) AS ledger_count'
                ' FROM tickets.tickets AS t'
                ' WHERE t.log_archived_at IS NULL'
                ' ORDER BY t.organization_id, t.id'
            )
            return await cursor.fetchall()

    async def events_with_seqs(
        self, task_id: uuid.UUID, seqs: list[int]
    ) -> list[Row]:
        """Return the events of a task with the given seqs, by seq."""
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(
                'SELECT * FROM tickets.events'
                ' WHERE ticket_id = %s AND seq = ANY(%s) ORDER BY seq',
                (task_id, seqs),
            )
            return await cursor.fetchall()

    async def ledger(self, task_id: uuid.UUID) -> list[Row]:
        """Return the budget ledger rows of a task, oldest first."""
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(
                'SELECT * FROM tickets.budget_ledger'
                ' WHERE ticket_id = %s ORDER BY recorded_at, id',
                (task_id,),
            )
            return await cursor.fetchall()

    async def archive(self, task_id: uuid.UUID, last_seq: int) -> bool:
        """Delete the events of a closed task and set ``log_archived_at``.

        Do this only after ClickHouse has every seq up to ``last_seq``.
        Return ``False`` and change nothing when the task is not closed,
        is archived, or has events after ``last_seq``. Also when a check
        is ``pending``: :meth:`expire_checks` reads it from Postgres.
        """
        async with self._pool.connection() as conn, conn.transaction():
            cursor = await conn.execute(
                'SELECT 1 FROM tickets.tickets AS t WHERE t.id = %s'
                " AND t.status = 'closed' AND t.log_archived_at IS NULL"
                ' AND t.last_seq = %s AND NOT EXISTS (SELECT 1 FROM ('
                " SELECT DISTINCT ON (e.payload->>'name')"
                " e.payload->>'verdict' AS verdict"
                ' FROM tickets.events AS e WHERE e.ticket_id = t.id'
                " AND e.type = 'check.reported'"
                " ORDER BY e.payload->>'name', e.seq DESC) AS c"
                " WHERE c.verdict = 'pending') FOR UPDATE",
                (task_id, last_seq),
            )
            if await cursor.fetchone() is None:
                return False
            await conn.execute(
                'DELETE FROM tickets.events WHERE ticket_id = %s',
                (task_id,),
            )
            await conn.execute(
                'UPDATE tickets.tickets SET log_archived_at = NOW()'
                ' WHERE id = %s',
                (task_id,),
            )
        return True

    @_retry_deadlock
    async def delete(
        self, organization_id: str, short_id: str, actor: Actor
    ) -> Row:
        """Delete a closed task and return its row.

        Its events, sessions, requests, budget ledger, and harness rows
        go by cascade; its dependency and project rows go here. The AI
        model spend of its ledger in this month goes to
        ``deleted_model_spend``, for the monthly spend cap of a model. A
        ``held`` dependent that no other gate holds is released. The
        secret resolutions and the ClickHouse rows (archived events,
        usage) stay, for the security and cost history.

        Raises:
            TaskNotFound: No such task.
            TaskOpen: The task, or a child or chain task, is not closed,
                the log of the task is not archived, its harness chain
                is not done, it has open secret resolutions, or it or a
                task in its chain has a ``trigger_outbox``,
                ``comment_outbox``, or ``fields_outbox`` row.

        """
        async with self._pool.connection() as conn, conn.transaction():
            task = await _fetch_one(
                conn,
                _SELECT_TASKS
                + ' WHERE organization_id = %s AND short_id = %s FOR UPDATE',
                (organization_id, short_id),
            )
            if task is None:
                raise TaskNotFound(short_id)
            # The cascade would remove events and ledger rows that the
            # sweep has not yet put in ClickHouse.
            if task['log_archived_at'] is None:
                raise TaskOpen(short_id)
            # The harness chain row of a root task cascades, so an open
            # task in its chain must not lose it. A legacy root has no
            # stored chain_id.
            chain_id = task['chain_id'] or task['id']
            cursor = await conn.execute(
                'SELECT 1 FROM tickets.tickets'
                " WHERE status <> 'closed' AND (id = %s OR chain_id = %s"
                ' OR (chain_id IS NULL AND id = %s)'
                ' OR (origin_kind = ANY(%s) AND origin_id = %s))'
                ' LIMIT 1',
                (
                    task['id'],
                    chain_id,
                    chain_id,
                    list(CHILD_ORIGIN_KINDS),
                    str(task['id']),
                ),
            )
            if await cursor.fetchone() is not None:
                raise TaskOpen(short_id)
            # The lease sweep still needs the chain row of a root that
            # waits for its fencers, and Broker.sweep joins the open
            # resolutions of a failed change hook to the task. A pending
            # trigger_outbox, comment_outbox, or fields_outbox row of the
            # task, or of a task in the chain of a root, needs the root
            # for its depth (ticket_trigger).
            cursor = await conn.execute(
                'SELECT 1 FROM harness.chains WHERE root_ticket_id = %s'
                " AND state IN ('running', 'fencing', 'stuck')"
                ' UNION ALL SELECT 1 FROM secrets.resolutions'
                " WHERE task_id = %s AND state IN ('pending', 'active')"
                ' UNION ALL SELECT 1 FROM tickets.trigger_outbox AS o'
                ' JOIN tickets.tickets AS c ON c.id = o.ticket_id'
                ' WHERE c.id = %s OR c.chain_id = %s'
                ' UNION ALL SELECT 1 FROM tickets.comment_outbox AS o'
                ' JOIN tickets.tickets AS c ON c.id = o.ticket_id'
                ' WHERE c.id = %s OR c.chain_id = %s'
                ' UNION ALL SELECT 1 FROM tickets.fields_outbox AS o'
                ' JOIN tickets.tickets AS c ON c.id = o.ticket_id'
                ' WHERE c.id = %s OR c.chain_id = %s'
                ' LIMIT 1',
                (task['id'],) * 8,
            )
            if await cursor.fetchone() is not None:
                raise TaskOpen(short_id)
            cursor = await conn.execute(
                'DELETE FROM tickets.ticket_dependencies'
                ' WHERE organization_id = %s'
                ' AND (dependent_ticket_id = %s'
                ' OR prerequisite_ticket_id = %s)'
                ' RETURNING dependent_ticket_id, gates',
                (organization_id, task['id'], task['id']),
            )
            # A held dependent of the task loses a gate.
            released = await _release_dependents(
                conn,
                [row[0] for row in await cursor.fetchall() if row[1]],
                actor,
            )
            await conn.execute(
                'DELETE FROM tickets.ticket_projects'
                ' WHERE organization_id = %s AND ticket_id = %s',
                (organization_id, task['id']),
            )
            # The ledger rows go by cascade. Keep the AI model spend of
            # this month, which the monthly spend cap of a model counts.
            await conn.execute(
                'INSERT INTO tickets.deleted_model_spend'
                ' (id, ai_model_id, cost, recorded_at)'
                ' SELECT id, ai_model_id, cost, recorded_at'
                ' FROM tickets.budget_ledger'
                ' WHERE ticket_id = %s AND ai_model_id IS NOT NULL'
                ' AND cost IS NOT NULL'
                " AND recorded_at >= date_trunc('month', NOW()"
                " AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'",
                (task['id'],),
            )
            await conn.execute(
                'DELETE FROM tickets.tickets WHERE id = %s', (task['id'],)
            )
        for dependent in released:
            await after_commit(
                dependent.task, dependent.events, outbox=dependent.outbox
            )
        return task

    async def set_control(
        self,
        organization_id: str,
        short_id: str,
        control: Control,
        actor: Actor,
        reason: CancelReason | None = None,
    ) -> Row:
        """Set the control value of a task and write its events.

        When a harness session is open, only ``control`` changes; the
        harness acts on it at its next turn boundary. One exception:
        ``run`` moves a ``paused`` task to ``running`` (``blocked`` when
        a request is open), because the harness works it. When no session is
        open, the status changes too: ``pause`` moves the task to
        ``paused``, ``run`` moves it back to ``queued`` (``blocked``
        when a request is open), and ``cancel`` closes it with the
        outcome ``cancelled_by_human`` and withdraws each open request.

        A cancel closes the task with ``reason`` as its
        ``outcome_reason``. Without one, the reason tells if a session
        was open: :data:`CANCELLED_WITHOUT_SESSION` or
        :data:`CANCELLED_WITH_SESSION`.

        Raises:
            TaskNotFound: No such task.
            TaskClosed: The task is closed.
            CancelPending: A cancel waits for the harness.
            WrongAssigneeKind: The task is a person ticket.

        """
        async with self._write(organization_id, short_id) as write:
            await _apply_control(write, control, actor, short_id, reason)
        return write.task

    async def cancel_tree(
        self,
        task: Row,
        actor: Actor,
        reason: CancelReason | None = None,
        *,
        skip_reopened: bool = False,
    ) -> list[str]:
        """Cancel ``task`` and each of its open agent descendants, with
        ``reason`` for each cancel (see :meth:`set_control`).

        The task goes first, then its descendants, parents before their
        children, so that a parent cannot wait on a child that it then
        makes again. A closed ticket is left alone, but its descendants
        are still cancelled. A ticket that closes, gets a cancel, or
        goes to a person while the walk runs is not an error.

        When ``task`` is the ticket of a workflow agent step, the walk
        skips a descendant that another run's agent step made, and its
        subtree: that run owns it (``parent_ticket``), and only its own
        cancel stops it.

        With ``skip_reopened`` (only the reconcile gives it), the walk
        also skips a descendant that a person reopened or handed off
        (``period_started_at`` is set), and its subtree: it is not the
        step's work (ADR 0028). Without it, the walk goes through the
        full subtree. ``task`` itself is never skipped for this. When a
        ticket goes to a person after the walk read the tree, the next
        walk starts at once, so that its subtree gets this skip.

        When ``task`` has a new period since the caller read it (a
        person reopened it), the walk does nothing: the caller's
        decision was about the old period.

        A ticket with a cancel makes no more children (:meth:`create`).
        A child that an agent made after a walk read the tree, before
        its parent's cancel, is found by the next walk, so the walks
        repeat until one finds no ticket to cancel.

        Returns:
            The short ids of the tickets that got the cancel.

        """
        cancelled: list[str] = []
        for _ in range(_CANCEL_TREE_WALKS):
            found = False
            for short_id in await self._uncancelled_tree(task, skip_reopened):
                found = True
                try:
                    await self.set_control(
                        task['organization_id'],
                        short_id,
                        'cancel',
                        actor,
                        reason,
                    )
                except WrongAssigneeKind:
                    # A person took the ticket after the read. Read the
                    # tree again before its subtree gets a write, so that
                    # the hand-off period applies.
                    break
                except (TaskNotFound, TaskClosed, CancelPending):
                    continue
                cancelled.append(short_id)
            if not found:
                return cancelled
        LOGGER.warning(
            'Ticket %s: the cancel walk stopped after %d walks',
            task['short_id'],
            _CANCEL_TREE_WALKS,
        )
        return cancelled

    async def cancel_initiative(
        self, organization_id: str, initiative_id: uuid.UUID, actor: Actor
    ) -> None:
        """Cancel each open ticket of a cancelled initiative. A ticket
        with an open session closes when its runner stops; see
        :meth:`set_control`. No ticket can join the initiative, so one
        pass finds all of them.

        A second call cancels what an interrupted call left open; the
        sweeper makes it (:meth:`uncancelled_initiatives`)."""
        # ponytail: one transaction per ticket, in the request. Move it to
        # a job when an initiative has thousands of open tickets.
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT short_id FROM tickets.tickets'
                ' WHERE organization_id = %s AND initiative_id = %s'
                " AND status <> 'closed'"
                # Parents first, as in cancel_tree.
                ' ORDER BY created_at, id',
                (organization_id, initiative_id),
            )
            found = await cursor.fetchall()
        for (short_id,) in found:
            with contextlib.suppress(TaskNotFound, TaskClosed):
                await self._cancel_in_initiative(
                    organization_id, short_id, initiative_id, actor
                )

    @_retry_deadlock
    async def _cancel_in_initiative(
        self,
        organization_id: str,
        short_id: str,
        initiative_id: uuid.UUID,
        actor: Actor,
    ) -> None:
        """Cancel the ticket, unless it left the initiative or the
        initiative is active again."""
        async with self._write(organization_id, short_id) as write:
            if write.task['initiative_id'] != initiative_id:
                return
            cursor = await write.conn.execute(
                'SELECT 1 FROM tickets.initiatives'
                " WHERE id = %s AND status = 'cancelled' FOR SHARE",
                (initiative_id,),
            )
            if await cursor.fetchone() is None:
                return
            if write.task['assignee_kind'] == 'person':
                await _close(
                    write, 'cancelled_by_human', INITIATIVE_CANCELLED, actor
                )
            else:
                await _apply_control(
                    write, 'cancel', actor, short_id, INITIATIVE_CANCELLED
                )

    async def uncancelled_initiatives(self) -> list[tuple[str, uuid.UUID]]:
        """Return the organization and the id of each cancelled
        initiative with an open ticket that has no cancel: its cancel was
        interrupted. A cancel of the last 5 minutes can still run."""
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT i.organization_id, i.id FROM tickets.initiatives AS i'
                " WHERE i.status = 'cancelled'"
                " AND i.updated_at < NOW() - INTERVAL '5 minutes'"
                ' AND EXISTS (SELECT 1 FROM tickets.tickets AS t'
                ' WHERE t.organization_id = i.organization_id'
                " AND t.initiative_id = i.id AND t.status <> 'closed'"
                " AND (t.assignee_kind = 'person' OR t.control <> 'cancel'))"
            )
            return await cursor.fetchall()

    async def _uncancelled_tree(
        self, task: Row, skip_reopened: bool = False
    ) -> list[str]:
        """Return the short ids of ``task`` and its descendants that
        are open agent tickets without a cancel, parents first.

        The descendants that another workflow run owns, and theirs, are
        left out when ``task`` is the ticket of a workflow step. A swarm
        project run is left out: the run controls it, not its planner. With
        ``skip_reopened``, so are the reopened or handed-off
        descendants, and theirs. When
        ``task`` has a new ``period_started_at``, the result is empty.
        """
        step = workflow_step_origin(task)
        run_id = step[0] if step else None
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                'WITH RECURSIVE down (organization_id, id, depth) AS ('
                ' SELECT organization_id, id, 0 FROM tickets.tickets'
                ' WHERE id = %s AND period_started_at IS NOT DISTINCT FROM'
                ' %s::timestamptz'
                ' UNION SELECT t.organization_id, t.id, down.depth + 1'
                ' FROM tickets.tickets AS t JOIN down'
                ' ON t.organization_id = down.organization_id'
                ' AND t.parent_id = down.id'
                " AND (%s::text IS NULL OR t.origin->>'workflow_run_id'"
                " IS NULL OR t.origin->>'workflow_run_id' = %s)"
                ' AND t.origin_kind <> %s'
                ' AND NOT (%s AND t.period_started_at IS NOT NULL))'
                ' SELECT t.short_id FROM tickets.tickets AS t JOIN down'
                ' ON t.id = down.id'
                " WHERE t.status <> 'closed' AND t.assignee_kind <> 'person'"
                " AND t.control <> 'cancel'"
                ' ORDER BY down.depth, t.created_at, t.id',
                (
                    task['id'],
                    task['period_started_at'],
                    run_id,
                    run_id,
                    SWARM_RUN_ORIGIN,
                    skip_reopened,
                ),
            )
            return [str(row[0]) for row in await cursor.fetchall()]

    async def reply(
        self,
        organization_id: str,
        short_id: str,
        body: str,
        actor: Actor,
        *,
        hold: bool = False,
        comment_key: str | None = None,
        slack_channel_id: str | None = None,
        on_closed: bool = False,
    ) -> Row:
        """Write a ``turn``; see :meth:`reply_changed`. Return the new
        row."""
        row, _ = await self.reply_changed(
            organization_id,
            short_id,
            body,
            actor,
            hold=hold,
            comment_key=comment_key,
            slack_channel_id=slack_channel_id,
            on_closed=on_closed,
        )
        return row

    async def reply_changed(
        self,
        organization_id: str,
        short_id: str,
        body: str,
        actor: Actor,
        *,
        hold: bool = False,
        comment_key: str | None = None,
        slack_channel_id: str | None = None,
        on_closed: bool = False,
    ) -> tuple[Row, bool]:
        """Write a human ``turn`` (H3); with ``hold``, also pause.
        Return the new row, and whether the write changed the ticket.

        ``slack_channel_id`` is the Slack code channel that the turn was
        written in; it goes in the payload.

        The harness reads the turn by seq at its next turn boundary
        (H7). The turn and the pause commit together.

        With ``on_closed``, a closed ticket takes the turn as a comment
        and stays closed. When its log is archived, the turn goes to
        Postgres after the archived events, as after a reopen (ADR
        0028), and the sweep archives the log again. A ``hold`` on a
        closed ticket is still refused.

        A ``comment_key`` is stored in the turn. When the ticket has a
        turn with the same key, nothing is written, also on a closed
        ticket: a repeat of a comment that committed before the close
        is not refused. Only the events in Postgres are checked: an
        archived log is not.

        Raises:
            TaskNotFound: No such task.
            TaskClosed: The task is closed, and ``hold``, or not
                ``on_closed`` and it has no turn with ``comment_key``.
            CancelPending: ``hold`` and a cancel waits for the harness.
            WrongAssigneeKind: ``hold`` on a person ticket.
            SlackChannelNotConnected: ``slack_channel_id`` is not the
                code channel of the ticket.

        """
        async with self._write(
            organization_id,
            short_id,
            closed=None if comment_key is not None or on_closed else False,
        ) as write:
            payload: Row = {'body': body}
            if comment_key is not None:
                if await _has_comment(
                    write.conn, write.task['id'], comment_key
                ):
                    return write.task, False
                payload['comment_key'] = comment_key
            if write.task['status'] == 'closed':
                if hold or not on_closed:
                    raise TaskClosed(short_id)
                if write.task['log_archived_at'] is not None:
                    await write.update(
                        {
                            'log_archived_at': None,
                            'archived_seq': write.task['last_seq'],
                        }
                    )
            if slack_channel_id:
                # A reply from a channel that is not the ticket's code
                # channel now (a stale route after a disconnect).
                if write.task['slack_channel_id'] != slack_channel_id:
                    raise SlackChannelNotConnected(short_id)
                payload['slack_channel_id'] = slack_channel_id
            turn = await write.event('turn', payload, actor)
            if actor.kind == 'human':
                write.outbox |= await _write_comment_outbox(
                    write.conn, write.task, turn
                )
            if hold:
                await _apply_control(write, 'pause', actor, short_id)
        return write.task, True

    @_retry_deadlock
    async def ask_holder(
        self,
        organization_id: str,
        short_id: str,
        question: str,
        actor: Actor,
        *,
        comment_key: str,
    ) -> bool:
        """Comment a question of the PM agent, and give it as a note to
        the person who holds the ticket. Nothing else changes: an open
        request stays open. Return ``False`` and write nothing when the
        last comment that is not from an agent is by ``actor``: nobody
        answered it. A repeat with the same ``comment_key`` writes nothing
        and returns ``True``.

        Raises:
            TaskNotFound: No such task.
            TaskClosed: The task is closed.
            WrongAssigneeKind: An agent holds the ticket. It would read
                the question as an instruction.

        """
        async with self._write(organization_id, short_id) as write:
            task = write.task
            if task['assignee_kind'] == 'agent':
                raise WrongAssigneeKind(short_id)
            if await _has_comment(write.conn, task['id'], comment_key):
                return True
            last = await _fetch_one(
                write.conn,
                'SELECT actor_id FROM tickets.events WHERE ticket_id = %s'
                " AND type = 'turn'"
                " AND actor_kind NOT IN ('agent', 'subagent')"
                ' ORDER BY seq DESC LIMIT 1',
                (task['id'],),
            )
            if last and last['actor_id'] == actor.id:
                return False
            await write.event(
                'turn', {'body': question, 'comment_key': comment_key}, actor
            )
            if task['assignee']:
                holder = _assignee_of(task)
                await write.event(
                    'handed_off',
                    {'from': holder, 'to': holder, 'note': question},
                    actor,
                )
        return True

    async def set_owner(
        self,
        organization_id: str,
        short_id: str,
        owner: str,
        actor: Actor,
    ) -> Row:
        """Give the task a new owner and write ``owner.changed``. When the
        owner decides the stage of the task, the new one gets it.

        Raises:
            TaskNotFound: No such task.
            TaskClosed: The task is closed.

        """
        async with self._write(organization_id, short_id) as write:
            if write.task['owner'] != owner:
                await write.event(
                    'owner.changed',
                    {'from': write.task['owner'], 'to': owner},
                    actor,
                )
                await write.update({'owner': owner})
                found = await _at_gate(write)
                if (
                    found
                    # Not while its approver agent has it.
                    and write.task['assignee_kind'] == 'person'
                    and write.task['assignee'] != owner
                    and _approves(write.task, *found, owner)
                ):
                    await _give(write, HandOff('person', owner), actor, True)
        return write.task

    async def set_slack_channel(
        self,
        organization_id: str,
        short_id: str,
        channel_id: str,
        actor: Actor,
    ) -> Row:
        """Connect the Slack code channel of the task and write
        ``slack_channel.connected``. The same channel again changes
        nothing.

        Raises:
            TaskNotFound: No such task.
            TaskClosed: The task is closed.
            SlackChannelSet: The task has a different channel, or
                another task has this channel.

        """
        try:
            async with self._write(organization_id, short_id) as write:
                existing = write.task['slack_channel_id']
                if existing == channel_id:
                    return write.task
                if existing:
                    raise SlackChannelSet(short_id)
                await write.event(
                    'slack_channel.connected',
                    {'channel_id': channel_id},
                    actor,
                )
                await write.update({'slack_channel_id': channel_id})
        except psycopg.errors.UniqueViolation as err:
            # Another ticket has the channel.
            raise SlackChannelSet(short_id) from err
        return write.task

    async def clear_slack_channel(
        self, organization_id: str, short_id: str, actor: Actor
    ) -> Row:
        """Disconnect the Slack code channel of the task and write
        ``slack_channel.disconnected``. A task with no channel changes
        nothing.

        Raises:
            TaskNotFound: No such task.
            TaskClosed: The task is closed.

        """
        async with self._write(organization_id, short_id) as write:
            channel = write.task['slack_channel_id']
            if channel:
                await write.event(
                    'slack_channel.disconnected',
                    {'channel_id': channel},
                    actor,
                )
                await write.update({'slack_channel_id': None})
        return write.task

    async def set_priority(
        self,
        organization_id: str,
        short_id: str,
        priority: Priority,
        actor: Actor,
    ) -> Row:
        """Set the priority of the task and write ``priority.changed``.

        Raises:
            TaskNotFound: No such task.
            TaskClosed: The task is closed.

        """
        async with self._write(organization_id, short_id) as write:
            if write.task['priority'] != priority:
                await write.event(
                    'priority.changed',
                    {'from': write.task['priority'], 'to': priority},
                    actor,
                )
                await write.update({'priority': priority})
        return write.task

    async def set_fields(
        self,
        organization_id: str,
        short_id: str,
        changes: Row,
        actor: Actor,
        *,
        roles_read: Row | None = None,
        check: abc.Callable[[Row], bool] | None = None,
        unclaimed: bool = False,
    ) -> Row:
        """Change fields of the task; see :meth:`set_fields_changed`.
        Return the new row."""
        row, _ = await self.set_fields_changed(
            organization_id,
            short_id,
            changes,
            actor,
            roles_read=roles_read,
            check=check,
            unclaimed=unclaimed,
        )
        return row

    @_retry_deadlock
    async def set_fields_changed(
        self,
        organization_id: str,
        short_id: str,
        changes: Row,
        actor: Actor,
        *,
        roles_read: Row | None = None,
        check: abc.Callable[[Row], bool] | None = None,
        unclaimed: bool = False,
    ) -> tuple[Row, bool]:
        """Change ``title``, ``description``, ``type``, ``due_date``,
        ``labels``, ``roles``, ``team_id``, or ``custom_fields`` of the
        task, and return the
        new row and whether the write changed it (the locked row had a
        value that differs). Each value that
        differs writes ``<field>.changed`` with ``from`` and ``to``
        (``team.changed`` with team ids for ``team_id``).
        Labels and role names must be normalized. ``custom_fields``
        merges into the stored values: a key that is not sent stays,
        and a ``None`` value removes its key. With ``unclaimed``, a
        change of the title or the description needs an agent ticket
        that is not claimed: its status is ``held`` or ``queued``, and
        no runner claimed it in its current attempt.

        On a ticket that follows a process, a new ``stage`` is a move; see
        :meth:`move_stage`.

        Raises:
            TaskNotFound: No such task.
            TaskClosed: The task is closed.
            RolesChanged: ``roles_read`` is given and the task has other
                :func:`effective_roles` now.
            TaskChanged: ``check`` returns false for the locked row.
            TaskClaimed: ``unclaimed`` is set and the agent claimed the
                task.
            stages.StageRefused: The process does not permit the move.
            SessionOpen: The move needs a hand-off, and an agent works the
                ticket.

        """
        async with self._write(organization_id, short_id) as write:
            await _check_roles(write, roles_read)
            if check is not None and not check(write.task):
                raise TaskChanged(short_id)
            if (
                unclaimed
                and any(
                    not same_value(write.task[field], changes[field])
                    for field in _TEXT_FIELDS
                    if field in changes
                )
                and await _claimed(write.conn, write.task)
            ):
                raise TaskClaimed(short_id)
            changed: Row = {}
            before = write.task
            fields: Row = changes.get('custom_fields') or {}
            process = await _process(write) if stages.FIELD in fields else None
            if process is not None:
                changes = {**changes, 'custom_fields': stages.split(fields)[0]}
            for field, value in changes.items():
                old = write.task[field]
                if field == 'custom_fields':
                    value = {
                        k: v
                        for k, v in {**old, **value}.items()
                        if v is not None
                    }
                if same_value(old, value):
                    continue
                await write.event(
                    f'{_EVENT_NAMES.get(field, field)}.changed',
                    {'from': _event_value(old), 'to': _event_value(value)},
                    actor,
                )
                changed[field] = (
                    _jsonb(value)
                    if field in ('roles', 'custom_fields')
                    else value
                )
            if changed:
                await write.update(changed)
            if 'custom_fields' in changed or 'labels' in changed:
                write.outbox |= await _write_fields_outbox(
                    write.conn,
                    write.task,
                    write.by_person,
                    before['custom_fields'] or {},
                    write.task['custom_fields'] or {},
                    _Labels(
                        before['labels'] or [], write.task['labels'] or []
                    ),
                )
            moved = process is not None and await _request_move(
                write, process, fields[stages.FIELD], None, actor
            )
        return write.task, bool(changed) or moved

    @_retry_deadlock
    async def rank(
        self,
        organization_id: str,
        short_id: str,
        after: str | None,
        actor: Actor,
    ) -> Row:
        """Put the task in the backlog right after the task ``after``,
        or first when ``after`` is ``None``, and write ``rank.changed``.

        The backlog is the ``queued`` inbox group, in the order of work
        (:mod:`.order`). The rank decides the order in an initiative;
        see :func:`_ranked_above`. When ``after`` is not ranked, it and
        each unranked backlog ticket before it get ranks first, in that
        order, so the backlog keeps the order a person saw. When two
        ranks get too close, every ranked ticket of the org gets a new
        rank in the same order.

        Raises:
            TaskNotFound: No such task, or no open task ``after``.
            TaskClosed: The task is closed.
            PlacedByPerson: The actor is an agent, and a person placed
                the task.

        """
        # One ranking at a time in an org, so two cannot read the same
        # gap. The org lock comes before the row lock: a ranking that
        # holds it updates the rows of other tickets.
        async with self._write(
            organization_id,
            short_id,
            advisory=f'tickets.rank:{organization_id}',
        ) as write:
            _check_placement(write.task, actor)
            rank = await _rank_after(
                write.conn, organization_id, write.task['id'], after
            )
            # A renumber can change the stored rank of this task too,
            # so read it again.
            cursor = await write.conn.execute(
                'SELECT backlog_rank FROM tickets.tickets WHERE id = %s',
                (write.task['id'],),
            )
            found = await cursor.fetchone()
            old = found[0] if found else None
            if old != rank:
                await write.event(
                    'rank.changed',
                    {
                        'from': old,
                        'to': rank,
                        'after': after,
                    },
                    actor,
                )
            # Also with the same rank: the person agrees with the place.
            await write.update(
                {'backlog_rank': rank, 'rank_placed_by': _placed_by(actor)}
            )
        return write.task

    async def nudge(
        self, organization_id: str, short_id: str, actor: Actor
    ) -> tuple[Row, Row]:
        """Write ``nudged`` (``to``: the person assignee) on an open
        task, and return the task and the event.

        Raises:
            TaskNotFound: No such task.
            TaskClosed: The task is closed.

        """
        async with self._write(organization_id, short_id) as write:
            event = await write.event(
                'nudged', {'to': write.task['assignee']}, actor
            )
        return write.task, event

    async def set_progress_note(
        self,
        organization_id: str,
        short_id: str,
        note: str | None,
        actor: Actor,
    ) -> Row:
        """Set or clear (``None``) the progress note of an open person
        ticket, with ``progress_note.changed``. The same note changes
        nothing.

        Raises:
            TaskNotFound: No such task.
            TaskClosed: The task is closed.
            WrongAssigneeKind: The task is an agent ticket.

        """
        async with self._write(organization_id, short_id) as write:
            if write.task['assignee_kind'] != 'person':
                raise WrongAssigneeKind(short_id)
            old = write.task['progress_note']
            if old != note:
                await write.event(
                    'progress_note.changed', {'from': old, 'to': note}, actor
                )
                await write.update({'progress_note': note})
        return write.task

    async def unrank(
        self, organization_id: str, short_id: str, actor: Actor
    ) -> Row:
        """Take the rank of the task away, so it is unranked again, and
        write ``rank.changed`` with ``to`` ``None``. Nothing changes and
        no event is written when it has no rank. The other tickets keep
        their ranks.

        Raises:
            TaskNotFound: No such task.
            TaskClosed: The task is closed.
            PlacedByPerson: The actor is an agent, and a person placed
                the task.

        """
        async with self._write(organization_id, short_id) as write:
            _check_placement(write.task, actor)
            old = write.task['backlog_rank']
            if old is not None:
                await write.event(
                    'rank.changed', {'from': old, 'to': None}, actor
                )
                await write.update(
                    {'backlog_rank': None, 'rank_placed_by': None}
                )
        return write.task

    async def label_counts(
        self, organization_id: str, prefix: str, limit: int
    ) -> list[Row]:
        """Return the labels of the org that start with ``prefix`` (a
        normalized label), each with its number of tickets: the label
        ``prefix`` itself first, then the most used.
        """
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(
                'SELECT label AS name, count(*) AS count'
                ' FROM tickets.tickets, unnest(labels) AS label'
                ' WHERE organization_id = %s AND label LIKE %s'
                ' AND NOT hidden'
                ' GROUP BY label'
                ' ORDER BY label = %s DESC, count(*) DESC, label LIMIT %s',
                (organization_id, escape_like(prefix) + '%', prefix, limit),
            )
            return await cursor.fetchall()

    async def acknowledge(
        self, organization_id: str, short_id: str, actor_id: str | None
    ) -> Row:
        """Mark a closed task as seen by ``actor_id``, and return it.

        The first acknowledgement stays. A closed task does not take
        events, so this changes only the row.

        Raises:
            TaskNotFound: No such task.
            TaskOpen: The task is not closed.

        """
        async with self._pool.connection() as conn:
            task = await _fetch_one(
                conn,
                'UPDATE tickets.tickets AS t'  # noqa: S608
                ' SET acknowledged_at = COALESCE(acknowledged_at, NOW()),'
                ' acknowledged_by = COALESCE(acknowledged_by, %s)'
                ' WHERE organization_id = %s AND short_id = %s'
                " AND status = 'closed' RETURNING t.*, " + READ_COLUMNS,
                (actor_id, organization_id, short_id),
            )
            if task is not None:
                return task
            cursor = await conn.execute(
                'SELECT 1 FROM tickets.tickets'
                ' WHERE organization_id = %s AND short_id = %s',
                (organization_id, short_id),
            )
            if await cursor.fetchone() is None:
                raise TaskNotFound(short_id)
            raise TaskOpen(short_id)

    # --- Relations ----------------------------------------------------

    @contextlib.asynccontextmanager
    async def _relate(
        self,
        organization_id: str,
        short_ids: list[str],
        *,
        advisory: str | None = None,
    ) -> abc.AsyncGenerator[_Relate]:
        """Lock tasks for a change to their relations, then publish.

        With ``advisory``, take that advisory lock before the task row
        locks. The tasks lock in the order of ``short_ids``. A dependency
        change gives the prerequisite first, as a close that releases
        dependents locks them (:func:`_release_dependents`), so the two
        cannot deadlock. A closed task takes relation events until its
        log is archived.

        Raises:
            TaskNotFound: No such task.
            TaskArchived: Every task is archived.

        """
        async with self._pool.connection() as conn:
            async with conn.transaction():
                if advisory is not None:
                    await conn.execute(
                        'SELECT pg_advisory_xact_lock(hashtext(%s))',
                        (advisory,),
                    )
                tasks = await _lock_tasks(conn, organization_id, short_ids)
                if all(task['log_archived_at'] is not None for task in tasks):
                    raise TaskArchived(', '.join(short_ids))
                relate = _Relate(conn, tasks)
                yield relate
                # Event writes change ``last_seq``.
                published = [
                    (await _fetch_task(conn, task_id), events)
                    for task_id, events in relate.events.items()
                ]
        for task, events in published:
            await after_commit(
                task, events, outbox=task['id'] in relate.outbox
            )

    @_retry_deadlock
    async def add_dependency(
        self,
        organization_id: str,
        dependent: str,
        prerequisite: str,
        actor: Actor,
        *,
        gates: bool = False,
    ) -> bool:
        """Make ``dependent`` require ``prerequisite``.

        Write ``dependency.added`` on both tasks, or only on the one that
        is not archived. With ``gates``, an open prerequisite holds the
        dependent (ADR 0028): a ``queued`` dependent becomes ``held``.
        A prerequisite that is closed with a ``done_*`` outcome does not
        hold it. A gate that makes a cycle of gates is refused, because
        no ticket in the cycle could start. When the dependency exists
        with another ``gates`` value, the value changes and the event is
        written again, with the new row. Return ``False`` and write no
        event when the dependency exists with the same value.

        Raises:
            SelfDependency: The two short ids are the same.
            TaskNotFound: No such task.
            TaskArchived: Both tasks are archived.
            GateCycle: ``gates``, and ``prerequisite`` waits on
                ``dependent`` through gates.
            TicketStarted: ``gates``, the dependent is not ``queued``,
                ``open``, or ``held``, and the dependency does not gate
                already.

        """
        if dependent == prerequisite:
            raise SelfDependency(dependent)
        # The lock on the gates of the organization comes first, so that
        # two gate adds cannot each miss the cycle that the other makes.
        async with self._relate(
            organization_id,
            [prerequisite, dependent],
            advisory=f'tickets.gate:{organization_id}' if gates else None,
        ) as relate:
            by_short_id = {task['short_id']: task for task in relate.tasks}
            task = by_short_id[dependent]
            if gates:
                cursor = await relate.conn.execute(
                    'SELECT 1 FROM tickets.ticket_dependencies'
                    ' WHERE organization_id = %s AND dependent_ticket_id = %s'
                    ' AND prerequisite_ticket_id = %s AND gates',
                    (
                        organization_id,
                        task['id'],
                        by_short_id[prerequisite]['id'],
                    ),
                )
                # The same value: nothing changes, even on a started
                # ticket or in a cycle that is older than the check.
                if await cursor.fetchone() is not None:
                    return False
                if task['status'] not in _NOT_STARTED:
                    raise TicketStarted(dependent)
                if await _gate_cycle(
                    relate.conn,
                    organization_id,
                    task['id'],
                    by_short_id[prerequisite]['id'],
                ):
                    raise GateCycle(dependent)
            row = await _fetch_one(
                relate.conn,
                'INSERT INTO tickets.ticket_dependencies'
                ' (organization_id, dependent_ticket_id,'
                ' prerequisite_ticket_id, created_by_kind, created_by,'
                ' gates) VALUES (%s, %s, %s, %s, %s, %s)'
                ' ON CONFLICT (organization_id, dependent_ticket_id,'
                ' prerequisite_ticket_id) DO UPDATE SET gates = EXCLUDED.gates'
                ' WHERE ticket_dependencies.gates <> EXCLUDED.gates'
                ' RETURNING *',
                (
                    organization_id,
                    task['id'],
                    by_short_id[prerequisite]['id'],
                    actor.kind,
                    actor.id,
                    gates,
                ),
            )
            if row is not None:
                await relate.event(
                    'dependency.added', _dependency_payload(relate, row), actor
                )
                if gates or task['status'] == 'held':
                    await relate.sync_gate(task, actor)
        return row is not None

    @_retry_deadlock
    async def remove_dependency(
        self,
        organization_id: str,
        dependent: str,
        prerequisite: str,
        actor: Actor,
    ) -> bool:
        """Remove the dependency of ``dependent`` on ``prerequisite``.

        Write ``dependency.removed``, with the removed row, as
        :meth:`add_dependency` writes ``dependency.added``. A ``held``
        dependent that no other gate holds is released. Return ``False``
        and write no event when there is no such dependency.

        Raises:
            TaskNotFound: No such task.
            TaskArchived: Both tasks are archived.

        """
        async with self._relate(
            organization_id, [prerequisite, dependent]
        ) as relate:
            by_short_id = {task['short_id']: task for task in relate.tasks}
            task = by_short_id[dependent]
            row = await _fetch_one(
                relate.conn,
                'DELETE FROM tickets.ticket_dependencies'
                ' WHERE organization_id = %s AND dependent_ticket_id = %s'
                ' AND prerequisite_ticket_id = %s RETURNING *',
                (organization_id, task['id'], by_short_id[prerequisite]['id']),
            )
            if row is not None:
                await relate.event(
                    'dependency.removed',
                    _dependency_payload(relate, row),
                    actor,
                )
                if row['gates']:
                    await relate.sync_gate(task, actor)
        return row is not None

    async def associate_project(
        self,
        organization_id: str,
        short_id: str,
        project_id: str,
        project_slug: str,
        actor: Actor,
    ) -> bool:
        """Associate a project with a task.

        The caller checks that the project is in the organization. Write
        ``project.associated``. Return ``False`` and write no event when
        the project is associated.

        Raises:
            TaskNotFound: No such task.
            TaskArchived: The task is archived.

        """
        async with self._relate(organization_id, [short_id]) as relate:
            row = await _fetch_one(
                relate.conn,
                'INSERT INTO tickets.ticket_projects (organization_id,'
                ' ticket_id, project_id, project_slug, added_by_kind,'
                ' added_by)'
                ' VALUES (%s, %s, %s, %s, %s, %s)'
                ' ON CONFLICT DO NOTHING RETURNING *',
                (
                    organization_id,
                    relate.tasks[0]['id'],
                    project_id,
                    project_slug,
                    actor.kind,
                    actor.id,
                ),
            )
            if row is not None:
                await relate.event(
                    'project.associated', lambda _: _json_row(row), actor
                )
        return row is not None

    async def dissociate_project(
        self,
        organization_id: str,
        short_id: str,
        project_id: str,
        actor: Actor,
    ) -> bool:
        """Remove a project association; write ``project.dissociated``
        with the removed row. Return ``False`` and write no event when
        the project is not associated.

        Raises:
            TaskNotFound: No such task.
            TaskArchived: The task is archived.

        """
        async with self._relate(organization_id, [short_id]) as relate:
            row = await _fetch_one(
                relate.conn,
                'DELETE FROM tickets.ticket_projects'
                ' WHERE organization_id = %s AND ticket_id = %s'
                ' AND project_id = %s RETURNING *',
                (organization_id, relate.tasks[0]['id'], project_id),
            )
            if row is not None:
                await relate.event(
                    'project.dissociated', lambda _: _json_row(row), actor
                )
        return row is not None

    async def has_comment(self, task_id: uuid.UUID, key: str) -> bool:
        """Return whether the ticket has a turn with ``comment_key``
        ``key`` in its log in Postgres."""
        async with self._pool.connection() as conn:
            return await _has_comment(conn, task_id, key)

    async def session_open(self, task_id: uuid.UUID) -> bool:
        """Return whether an agent session is open on the ticket."""
        async with self._pool.connection() as conn:
            return await _session_open(conn, task_id)

    async def workflow_run_status(
        self, organization_id: str, task: Row
    ) -> str | None:
        """Return the status of the workflow run that made ``task``
        (``origin.workflow_run_id``); ``None`` when no run of the
        organization made it."""
        run_id = _origin_run_id(task, 'workflow_run_id')
        if run_id is None:
            return None
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT status FROM workflow_runtime.runs'
                ' WHERE organization_id = %s AND id = %s',
                (organization_id, run_id),
            )
            found = await cursor.fetchone()
        return found[0] if found else None

    async def workflow_run(
        self, organization_id: str, task: Row
    ) -> Row | None:
        """Return the ``id`` of the workflow run that made ``task``, with
        an agent step or a ``create_ticket`` step, and the slug and the
        name of its workflow; ``None`` when no run of the organization
        made it."""
        run_id = _origin_run_id(task, 'workflow_run_id', CREATED_BY_RUN)
        if run_id is None:
            return None
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(
                'SELECT r.id, w.slug AS workflow_slug,'
                ' w.name AS workflow_name FROM workflow_runtime.runs AS r'
                ' JOIN workflows.workflows AS w ON w.id = r.workflow_id'
                ' WHERE r.organization_id = %s AND r.id = %s',
                (organization_id, run_id),
            )
            return await cursor.fetchone()

    async def links(
        self,
        organization_id: str,
        task_id: uuid.UUID,
        kind: LinkKind | None = None,
    ) -> list[Row]:
        """Return the links of a ticket and of its descendants, oldest
        first, only of ``kind`` when it is given. A URL is listed once,
        from the closest ticket that has it. ``via`` is the short id of
        the descendant that a link comes from, or ``None`` for the
        ticket's own link."""
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(
                _LINKS, (organization_id, task_id, kind, kind)
            )
            return await cursor.fetchall()

    async def add_link(
        self,
        organization_id: str,
        short_id: str,
        link: Link,
        actor: Actor,
    ) -> tuple[Row, bool]:
        """Add a link to a ticket and write ``link.added``. Return the
        row and ``True``; when the ticket has the URL, return its row and
        ``False``, and write no event.

        Raises:
            TaskNotFound: No such task.
            TaskArchived: The task is archived.

        """
        async with self._relate(organization_id, [short_id]) as relate:
            row = await _fetch_one(
                relate.conn,
                'INSERT INTO tickets.ticket_links (organization_id,'
                ' ticket_id, url, title, kind, added_by_kind, added_by)'
                ' VALUES (%s, %s, %s, %s, %s, %s, %s)'
                ' ON CONFLICT DO NOTHING RETURNING *',
                (
                    organization_id,
                    relate.tasks[0]['id'],
                    link.url,
                    link.title,
                    link.kind,
                    actor.kind,
                    actor.id,
                ),
            )
            if row is None:
                existing = await _fetch_one(
                    relate.conn,
                    'SELECT * FROM tickets.ticket_links'
                    ' WHERE organization_id = %s AND ticket_id = %s'
                    ' AND url = %s',
                    (organization_id, relate.tasks[0]['id'], link.url),
                )
                # The row of the conflict: the ticket lock keeps it.
                return typing.cast('Row', existing), False
            await relate.event('link.added', lambda _: _json_row(row), actor)
        return row, True

    async def remove_link(
        self, organization_id: str, short_id: str, url: str, actor: Actor
    ) -> bool:
        """Remove a link; write ``link.removed`` with the removed row.
        Return ``False`` and write no event when the ticket has no such
        link.

        Raises:
            TaskNotFound: No such task.
            TaskArchived: The task is archived.

        """
        async with self._relate(organization_id, [short_id]) as relate:
            row = await _fetch_one(
                relate.conn,
                'DELETE FROM tickets.ticket_links'
                ' WHERE organization_id = %s AND ticket_id = %s'
                ' AND url = %s RETURNING *',
                (organization_id, relate.tasks[0]['id'], url),
            )
            if row is not None:
                await relate.event(
                    'link.removed', lambda _: _json_row(row), actor
                )
        return row is not None

    async def error_link(
        self,
        organization_id: str,
        project_id: str,
        source: str,
        environment: str,
        error_id: str,
    ) -> Row | None:
        """Return ``id`` and ``short_id`` of the ticket of an error.

        One error can be seen in many environments, so a link made in
        another environment counts; the link of ``environment`` wins.
        """
        async with self._pool.connection() as conn:
            return await _fetch_one(
                conn,
                'SELECT t.id, t.short_id FROM tickets.ticket_errors AS e'
                ' JOIN tickets.tickets AS t'
                ' ON t.organization_id = e.organization_id'
                ' AND t.id = e.ticket_id'
                ' WHERE e.organization_id = %s AND e.project_id = %s'
                ' AND e.source = %s AND e.error_id = %s'
                ' ORDER BY e.environment = %s DESC, e.added_at DESC LIMIT 1',
                (organization_id, project_id, source, error_id, environment),
            )

    async def set_error_link(
        self,
        organization_id: str,
        ticket: str,
        project_id: str,
        source: str,
        environment: str,
        error_id: str,
        actor: Actor,
    ) -> Row | None:
        """Link an error to the ticket with the id or short id
        ``ticket``; replace an earlier link of the error. Return ``id``
        and ``short_id`` of the ticket, or ``None`` when the
        organization does not have it."""
        async with self._pool.connection() as conn:
            return await _fetch_one(
                conn,
                'WITH t AS (SELECT organization_id, id, short_id'
                ' FROM tickets.tickets WHERE organization_id = %s'
                ' AND (short_id = %s OR id::text = %s)),'
                ' linked AS (INSERT INTO tickets.ticket_errors'
                ' (organization_id, ticket_id, project_id, source,'
                ' environment, error_id, added_by_kind, added_by)'
                ' SELECT organization_id, id, %s, %s, %s, %s, %s, %s FROM t'
                ' ON CONFLICT (organization_id, project_id, source,'
                ' environment, error_id) DO UPDATE SET'
                ' ticket_id = EXCLUDED.ticket_id,'
                ' added_by_kind = EXCLUDED.added_by_kind,'
                ' added_by = EXCLUDED.added_by, added_at = NOW())'
                ' SELECT id, short_id FROM t',
                (
                    organization_id,
                    ticket.upper(),
                    ticket.lower(),
                    project_id,
                    source,
                    environment,
                    error_id,
                    actor.kind,
                    actor.id,
                ),
            )

    async def attachment_event(
        self,
        organization_id: str,
        short_id: str,
        event_type: typing.Literal['attachment.added', 'attachment.removed'],
        payload: Row,
        actor: Actor,
    ) -> None:
        """Write that a file was attached to a ticket, or removed. The
        file is an ``Upload`` node of the graph.

        Raises:
            TaskNotFound: No such task.
            TaskArchived: The task is archived.

        """
        async with self._relate(organization_id, [short_id]) as relate:
            await relate.event(event_type, lambda _: payload, actor)

    async def relations(self, task: Row) -> dict[str, typing.Any]:
        """Return the tasks related to ``task``.

        ``requires`` and ``required_by`` are its dependencies in the two
        directions, oldest link first. Each is the other task, with the
        ``linked_by_kind``, ``linked_by``, and ``linked_at`` of the link.
        ``parent`` and ``children`` come from ``parent_id``. ``tree``
        is the state of the tree of the task, computed now: its root
        ticket, and the number of tickets in the tree and of those that
        are not closed.

        All reads use one snapshot, and the parent comes from the current
        row, not from ``task``. Thus a move that occurs after the caller
        read ``task`` cannot give a parent and a tree that disagree.
        """
        params = (task['organization_id'], task['id'])
        async with (
            self._pool.connection() as conn,
            conn.transaction(),
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(
                'SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY'
            )
            await cursor.execute(
                _LINKED_TASKS.format(
                    other=sql.Identifier('prerequisite_ticket_id'),
                    this=sql.Identifier('dependent_ticket_id'),
                ),
                params,
            )
            requires = await cursor.fetchall()
            await cursor.execute(
                _LINKED_TASKS.format(
                    other=sql.Identifier('dependent_ticket_id'),
                    this=sql.Identifier('prerequisite_ticket_id'),
                ),
                params,
            )
            required_by = await cursor.fetchall()
            await cursor.execute(
                _SELECT_TASKS  # noqa: S608
                + ' WHERE t.organization_id = %s AND t.id = ('
                'SELECT c.parent_id FROM tickets.tickets AS c'
                ' WHERE c.organization_id = %s AND c.id = %s)',
                (task['organization_id'], *params),
            )
            parent = await cursor.fetchone()
            await cursor.execute(
                # A dependency stays: it says why a ticket waits.
                _SELECT_TASKS + ' WHERE organization_id = %s'
                ' AND parent_id = %s AND NOT hidden'
                ' ORDER BY created_at, id',
                params,
            )
            children = await cursor.fetchall()
            await cursor.execute(_TREE, (task['id'],))
            tree = await cursor.fetchone()
        return {
            'requires': requires,
            'required_by': required_by,
            'parent': parent,
            'children': children,
            'tree': tree,
        }

    @_retry_deadlock
    async def set_parent(
        self,
        organization_id: str,
        short_id: str,
        parent: str | None,
        actor: Actor,
        *,
        skip_gates: bool = False,
    ) -> None:
        """Move the task, with its descendants, under ``parent``, or make
        it a root when ``parent`` is ``None``. They get the initiative
        of the new parent; a new root keeps its initiative.

        The ancestors of the new parent are read under an advisory lock
        on the organization (:func:`_lock_trees`), so two moves at once
        cannot make a cycle.
        Write ``parent.changed`` with the old and new parent. Write no
        event when the parent does not change.

        Raises:
            TaskNotFound: No such task.
            TaskArchived: The log of the task is archived.
            ParentCycle: The task is ``parent`` or one of its ancestors.
            InitiativeClosed: The initiative of ``parent`` is not active.
            stages.GateOpen: See :func:`_move`.

        """
        moved: list[_Write] = []
        async with self._pool.connection() as conn:
            async with conn.transaction():
                await _lock_trees(conn, organization_id)
                tasks = await _lock_tasks(
                    conn,
                    organization_id,
                    [short_id] if parent is None else [short_id, parent],
                )
                by_short_id = {t['short_id']: t for t in tasks}
                task = by_short_id[short_id]
                if task['log_archived_at'] is not None:
                    raise TaskArchived(short_id)
                new = None if parent is None else by_short_id[parent]
                new_id = None if new is None else new['id']
                if task['parent_id'] == new_id:
                    return
                if new is not None:
                    cursor = await conn.execute(
                        _IS_ANCESTOR, (new_id, task['id'])
                    )
                    if await cursor.fetchone() is not None:
                        raise ParentCycle(short_id)
                    if new['initiative_id'] not in (
                        None,
                        task['initiative_id'],
                    ):
                        await _lock_active(conn, new['initiative_id'])
                old = None
                if task['parent_id'] is not None:
                    cursor = await conn.execute(
                        'SELECT short_id FROM tickets.tickets WHERE id = %s',
                        (task['parent_id'],),
                    )
                    (old,) = await cursor.fetchone() or (None,)
                event = await _append_event(
                    conn,
                    task['id'],
                    'parent.changed',
                    {'from': old, 'to': parent},
                    actor,
                )
                # After the event, so that the row has its new last_seq.
                task = await _update_task(
                    conn, task['id'], {'parent_id': new_id}
                )
                if new is not None:
                    moved = await _move(
                        conn,
                        [task['id']],
                        new['initiative_id'],
                        _initiative(new).get('key'),
                        actor,
                        skip_gates=skip_gates,
                    )
        await _publish_moved([_Write(conn, task, [event]), *moved])

    @_retry_deadlock
    async def set_initiative(
        self,
        organization_id: str,
        short_id: str,
        initiative: str | None,
        actor: Actor,
        *,
        skip_gates: bool = False,
    ) -> Row:
        """Move the task, with its descendants, to the initiative with
        this key, or to no initiative, and return it. Each ticket that
        changes gets ``initiative.changed`` with the old and new key. A
        closed task moves too.

        Raises:
            TaskNotFound: No such task.
            InitiativeNotFound: No such initiative.
            InitiativeClosed: The initiative is not active.
            FollowsParent: The task has a parent, so it can only have
                the initiative of its parent.
            stages.GateOpen: See :func:`_move`.

        """
        task, _ = await self._set_initiative(
            organization_id, short_id, initiative, actor, skip_gates=skip_gates
        )
        return task

    @_retry_deadlock
    async def join_initiative(
        self,
        organization_id: str,
        short_id: str,
        initiative: str,
        actor: Actor,
        *,
        check: abc.Callable[[Row], bool] | None = None,
    ) -> tuple[Row, bool]:
        """Put a task that has no initiative, with its descendants, in
        the initiative with this key. Return it, and whether it changed.
        ``check`` gets the locked row before the task joins.

        Raises:
            OtherInitiative: The task is in a different initiative.
            TaskChanged: ``check`` returned false.

        And the errors of :meth:`set_initiative`.

        """
        return await self._set_initiative(
            organization_id,
            short_id,
            initiative,
            actor,
            join=True,
            check=check,
        )

    async def _set_initiative(
        self,
        organization_id: str,
        short_id: str,
        initiative: str | None,
        actor: Actor,
        *,
        skip_gates: bool = False,
        join: bool = False,
        check: abc.Callable[[Row], bool] | None = None,
    ) -> tuple[Row, bool]:
        """See :meth:`set_initiative` and, for ``join`` and ``check``,
        :meth:`join_initiative`."""
        async with self._pool.connection() as conn:
            async with conn.transaction():
                await _lock_trees(conn, organization_id)
                new_id = await _initiative_id(
                    conn, organization_id, initiative
                )
                task = await _lock_task(
                    conn, organization_id, short_id, closed=None
                )
                if task['initiative_id'] == new_id:
                    return task, False
                if join and task['initiative_id'] is not None:
                    raise OtherInitiative(short_id)
                if task['parent_id'] is not None:
                    raise FollowsParent(short_id)
                if check is not None and not check(task):
                    raise TaskChanged(short_id)
                moved = await _move(
                    conn,
                    [task['id']],
                    new_id,
                    initiative,
                    actor,
                    skip_gates=skip_gates,
                )
        await _publish_moved(moved)
        return next(w.task for w in moved if w.task['id'] == task['id']), True

    @_retry_deadlock
    async def add_to_initiative(
        self,
        organization_id: str,
        initiative: str,
        actor: Actor,
        *,
        skip_gates: bool = False,
        **filters: typing.Any,
    ) -> tuple[int, int]:
        """Move each task that ``filters`` find (see :meth:`search`),
        with its descendants, to the initiative. Return the number of
        tickets that moved, and the number that the filters found and
        that did not, because the parent of the ticket did not move.

        Raises:
            InitiativeNotFound: No such initiative.
            InitiativeClosed: The initiative is not active.
            TooManyTickets: The filters find too many tasks.
            stages.GateOpen: See :func:`_move`.

        """
        conditions, params = _search_filters(organization_id, **filters)
        async with self._pool.connection() as conn:
            # The search can be slow, so it runs before the locks.
            async with conn.transaction():
                new_id = await _initiative_id(
                    conn, organization_id, initiative
                )
            cursor = await conn.execute(
                sql.SQL(
                    'SELECT id FROM tickets.tickets AS t WHERE {where}'
                    ' AND initiative_id IS DISTINCT FROM %s LIMIT %s'
                ).format(where=sql.SQL(' AND ').join(conditions)),
                [*params, new_id, MAX_MOVED + 1],
            )
            found = [id_ for (id_,) in await cursor.fetchall()]
            if len(found) > MAX_MOVED:
                raise TooManyTickets
            async with conn.transaction():
                await _lock_trees(conn, organization_id)
                # It can close during the search.
                new_id = await _initiative_id(
                    conn, organization_id, initiative
                )
                # Another move can take a ticket there during the search.
                cursor = await conn.execute(
                    'SELECT id, parent_id IS NULL FROM tickets.tickets'
                    ' WHERE id = ANY(%s)'
                    ' AND initiative_id IS DISTINCT FROM %s',
                    (found, new_id),
                )
                roots = dict(await cursor.fetchall())
                moved = await _move(
                    conn,
                    [id_ for id_, is_root in roots.items() if is_root],
                    new_id,
                    initiative,
                    actor,
                    skip_gates=skip_gates,
                )
        await _publish_moved(moved)
        return len(moved), len(roots.keys() - {w.task['id'] for w in moved})

    async def projects(self, task: Row) -> list[Row]:
        """Return the projects associated with ``task``, oldest first."""
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(
                'SELECT * FROM tickets.ticket_projects'
                ' WHERE organization_id = %s AND ticket_id = %s'
                ' ORDER BY added_at, project_id',
                (task['organization_id'], task['id']),
            )
            return await cursor.fetchall()

    async def speaker(self, task: Row) -> str | None:
        """Return the person whose words the agent of ``task`` has now:
        who commented, reopened, handed off, or resolved a request last,
        else who made the ticket.

        ``None`` when that is not a person. A workflow writes the
        description of its tickets, also when a person started the run.
        """
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            # By seq, not by time: the time of an event is the start of
            # its transaction, which is not the order of the ticket.
            await cursor.execute(
                'SELECT actor_kind, actor_id'
                ' FROM tickets.events WHERE ticket_id = %(id)s'
                " AND ((type = 'turn' AND actor_kind <> 'agent')"
                " OR type IN ('handed_off', 'reopened', 'request.resolved'))"
                ' ORDER BY seq DESC LIMIT 1',
                {'id': task['id']},
            )
            last = await cursor.fetchone()
        if last:
            return last['actor_id'] if last['actor_kind'] == 'human' else None
        if (
            task['origin_kind'] != 'human'
            # The turns are in ClickHouse: nobody knows here who was last.
            # A first archive keeps archived_seq null.
            or task['archived_seq']
            or task['log_archived_at'] is not None
            or workflow_step_origin(task)
            or created_by_workflow(task)
        ):
            return None
        origin: Row = task['origin'] or {}
        user: str | None = origin.get('user')
        return user

    async def history(
        self, task: Row, max_seq: int | None = None
    ) -> tuple[list[Row], list[Row]]:
        """Return the human ``turn``, ``handed_off``, and ``reopened``
        events, the last agent ``text`` turn of each session, and the
        resolved requests of ``task``, oldest first, for the history of
        a new session. A withdrawn request is resolved. The last agent
        turn of a session is its result, so a reopened ticket sees what
        the earlier sessions found.

        When ``max_seq`` is set, only events with ``seq <= max_seq`` are
        returned. The session reads the later events as events.

        A closed task opens no session, so the log is not archived. The
        turns up to ``archived_seq`` of a task that was reopened after
        an archive come from ClickHouse.
        """
        archived: list[Row] = []
        if task['archived_seq']:
            until = task['archived_seq']
            if max_seq is not None:
                until = min(until, max_seq)
            archived = await log.archived_history(task, until)
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            # ponytail: the agent-turn branch reads every event of the
            # ticket (only the (ticket_id, seq) key exists). It runs once
            # per session start; add a partial index on agent text turns
            # if that gets slow on tickets with many events.
            await cursor.execute(
                'SELECT seq, type, at, actor_id, actor_kind, payload'
                ' FROM tickets.events WHERE ticket_id = %(id)s'
                " AND ((type = 'turn' AND actor_kind = 'human')"
                " OR type IN ('handed_off', 'reopened'))"
                ' AND (%(max)s::bigint IS NULL OR seq <= %(max)s)'
                ' UNION ALL (SELECT DISTINCT ON (session_id)'
                ' seq, type, at, actor_id, actor_kind, payload'
                ' FROM tickets.events WHERE ticket_id = %(id)s'
                " AND type = 'turn' AND actor_kind = 'agent'"
                " AND payload->>'kind' = 'text'"
                ' AND (%(max)s::bigint IS NULL OR seq <= %(max)s)'
                ' ORDER BY session_id, seq DESC) ORDER BY seq',
                {'id': task['id'], 'max': max_seq},
            )
            turns = archived + await cursor.fetchall()
            await cursor.execute(
                'SELECT * FROM tickets.requests WHERE ticket_id = %s'
                ' AND resolved_at IS NOT NULL ORDER BY resolved_at, id',
                (task['id'],),
            )
            return turns, await cursor.fetchall()

    async def delegated(self, task: Row) -> list[Row]:
        """Return the tickets that ``task`` delegated, oldest first.

        They come from the origin link, not from ``parent_id``, so a
        ticket that a person moves to another parent stays in the
        history of the ticket that delegated it.
        """
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(
                _SELECT_TASKS + ' WHERE organization_id = %s'
                ' AND origin_kind = ANY(%s) AND origin_id = %s'
                ' ORDER BY created_at, id',
                (
                    task['organization_id'],
                    list(CHILD_ORIGIN_KINDS),
                    str(task['id']),
                ),
            )
            return await cursor.fetchall()

    # --- Harness ------------------------------------------------------

    async def open_session(
        self,
        organization_id: str,
        short_id: str,
        *,
        key: str,
        harness_instance: str | None,
        max_concurrent: int | None,
        actor: Actor,
    ) -> tuple[Row, Row, bool]:
        """Open a harness session; return the task, it, and if it is new.

        A repeat with the same ``key`` returns the first session. A new
        session moves a ``queued`` or ``blocked`` task with no open
        request to ``running`` when the control value is ``run``.

        Raises:
            TaskNotFound: No such task.
            TaskClosed: The task is closed.
            CancelPending: The control value is ``cancel``.
            ConcurrencyLimit: ``max_concurrent`` other tasks of the
                agent have an open session.
            TicketHeld: An open gating prerequisite holds the task.
            WrongAssigneeKind: The task is a person ticket.

        """
        async with self._write(organization_id, short_id) as write:
            task = write.task
            if task['assignee_kind'] == 'person':
                raise WrongAssigneeKind(short_id)
            if task['control'] == 'cancel':
                raise CancelPending(short_id)
            session = await _fetch_one(
                write.conn,
                'SELECT * FROM tickets.sessions'
                ' WHERE ticket_id = %s AND session_key = %s',
                (task['id'], key),
            )
            if session is not None:
                return task, session, False
            if task['status'] == 'held':
                raise TicketHeld(short_id)
            await _lock_agent(write.conn, task['agent_id'])
            if max_concurrent is not None:
                await _check_concurrency(
                    write.conn,
                    task['agent_id'],
                    task['id'],
                    max_concurrent,
                )
            session = await _fetch_one(
                write.conn,
                'INSERT INTO tickets.sessions'
                ' (id, ticket_id, agent_id, session_key, harness_instance,'
                ' approves, stage)'
                ' VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING *',
                (
                    uuid.uuid4(),
                    task['id'],
                    task['agent_id'],
                    key,
                    harness_instance,
                    task['deciding'],
                    stages.current(task),
                ),
            )
            if session is None:  # pragma: no cover - RETURNING yields a row
                raise RuntimeError('session insert returned no row')
            await write.event(
                'session.opened',
                {
                    'session_id': str(session['id']),
                    'session_key': key,
                    'harness_instance': harness_instance,
                },
                actor,
                session_id=session['id'],
            )
            if (
                task['control'] == 'run'
                and task['status'] in ('queued', 'blocked')
                and not await _request_open(write.conn, task['id'])
            ):
                await _set_status(write, 'running', 'session_opened', actor)
        return write.task, session, True

    async def heartbeat(
        self,
        organization_id: str,
        short_id: str,
        session_id: uuid.UUID,
        *,
        timeout_seconds: int | None,
        system: Actor,
    ) -> Row:
        """Record a heartbeat of an open session; return the task.

        When the task has run longer than ``timeout_seconds`` since its
        first session after its last handoff opened, close it with
        ``exceeded_ceiling``.

        Raises:
            TaskNotFound: No such task.
            TaskClosed: The task is closed.
            SessionNotFound: The task has no such session.
            SessionClosed: The session is closed.

        """
        async with self._write(organization_id, short_id) as write:
            session = await _open_session(
                write.conn, write.task['id'], session_id
            )
            await write.conn.execute(
                'UPDATE tickets.sessions SET heartbeat_at = NOW()'
                ' WHERE id = %s',
                (session['id'],),
            )
            if timeout_seconds is not None:
                # The timeout counts from the first session after the
                # last handoff: an agent period starts there (ADR 0028).
                cursor = await write.conn.execute(
                    'SELECT NOW() - min(opened_at) > make_interval(secs => %s)'
                    ' FROM tickets.sessions WHERE ticket_id = %s'
                    " AND opened_at > COALESCE(%s::timestamptz, '-infinity')",
                    (
                        timeout_seconds,
                        write.task['id'],
                        write.task['period_started_at'],
                    ),
                )
                row = await cursor.fetchone()
                if row and row[0]:
                    await _close(
                        write, 'exceeded_ceiling', 'task_timeout', system
                    )
        return write.task

    @_retry_deadlock
    async def close_session(
        self,
        organization_id: str,
        short_id: str,
        session_id: uuid.UUID,
        reason: str,
        actor: Actor,
        *,
        stale_seconds: int | None = None,
    ) -> Row:
        """Close a session and write ``session.closed``; return the task.

        A closed session stays closed; closing it again changes nothing.
        With ``stale_seconds``, the session closes only when its last
        sign of life (``heartbeat_at``, else ``opened_at``) is older.
        When no session remains open, the status follows the control
        value, as in :meth:`set_control`: ``pause`` moves the task to
        ``paused`` (a ``held`` task stays ``held``), ``run`` moves a
        ``running`` task back to ``queued``, and ``cancel`` closes it with
        ``cancelled_by_human``. A ``heartbeat_lost`` close of a
        ``running`` task increments ``runner_lost_count``, as in
        :func:`requeue_chain`; at ``RUNNER_LOST_LIMIT`` the task closes
        as ``failed_external`` (``runner_lost``).

        Raises:
            TaskNotFound: No such task.
            TaskClosed: The task is closed.
            SessionNotFound: The task has no such session.

        """
        async with self._write(organization_id, short_id) as write:
            task = write.task
            session = await _session(write.conn, task['id'], session_id)
            if session['closed_at'] is not None:
                return task
            if stale_seconds is not None and not await _stale(
                write.conn, session_id, stale_seconds
            ):
                return task
            await write.conn.execute(
                'UPDATE tickets.sessions'
                ' SET closed_at = NOW(), close_reason = %s WHERE id = %s',
                (reason, session_id),
            )
            await write.event(
                'session.closed',
                {'session_id': str(session_id), 'reason': reason},
                actor,
                session_id=session_id,
            )
            if not await _session_open(write.conn, task['id']):
                running = task['status'] == 'running'
                if running and reason == 'heartbeat_lost':
                    # The runner left in the middle of the work, as in
                    # requeue_chain: count it before the control value
                    # applies. The first path to see it counts it; the
                    # other then sees ``queued`` or ``paused``.
                    await write.update(
                        {'runner_lost_count': task['runner_lost_count'] + 1}
                    )
                if task['control'] == 'cancel':
                    await _close(
                        write,
                        'cancelled_by_human',
                        await _cancel_reason(write.conn, task['id']),
                        actor,
                    )
                elif await _hand_over(write, session, actor):
                    pass
                elif (
                    running
                    and write.task['runner_lost_count'] >= RUNNER_LOST_LIMIT
                ):
                    # As in requeue_chain, a reported external write
                    # comes first.
                    await _close(
                        write,
                        'failed_external',
                        EXTERNAL_WRITE_REPORTED
                        if task['external_write_at'] is not None
                        else RUNNER_LOST,
                        actor,
                    )
                elif task['control'] == 'pause':
                    if task['status'] not in ('paused', 'held'):
                        await _set_status(
                            write, 'paused', 'session_closed', actor
                        )
                elif running:
                    await _set_status(write, 'queued', 'session_closed', actor)
        return write.task

    async def stale_sessions(self, stale_seconds: int) -> list[Row]:
        """Return open sessions with no sign of life in ``stale_seconds``.

        Each row has the session ``id`` and the ``organization_id`` and
        ``short_id`` of its task.
        """
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(
                'SELECT s.id, t.organization_id, t.short_id'
                ' FROM tickets.sessions AS s'
                ' JOIN tickets.tickets AS t ON t.id = s.ticket_id'
                ' WHERE s.closed_at IS NULL'
                ' AND COALESCE(s.heartbeat_at, s.opened_at)'
                ' < NOW() - make_interval(secs => %s)',
                (stale_seconds,),
            )
            return await cursor.fetchall()

    async def expire_requests(self, actor: Actor) -> int:
        """Expire each open request past its ``expires_at``.

        Each request gets the status ``expired`` and the event
        ``request.expired``. A ``blocked`` ticket with no other open
        request changes as for a resolve (:meth:`resolve_request`).
        Return the number of requests expired.
        """
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT t.organization_id, t.short_id, r.id'
                ' FROM tickets.requests AS r'
                ' JOIN tickets.tickets AS t ON t.id = r.ticket_id'
                " WHERE r.status = 'open' AND r.expires_at <= NOW()"
                " AND t.status <> 'closed'"
            )
            due = await cursor.fetchall()
        expired = 0
        for organization_id, short_id, request_id in due:
            try:
                async with self._write(organization_id, short_id) as write:
                    cursor = await write.conn.execute(
                        "UPDATE tickets.requests SET status = 'expired',"
                        ' resolved_at = NOW()'
                        " WHERE id = %s AND status = 'open'"
                        ' AND expires_at <= NOW() RETURNING id',
                        (request_id,),
                    )
                    if await cursor.fetchone() is None:
                        continue  # Resolved or withdrawn after the read.
                    await write.event(
                        'request.expired',
                        {'request_id': str(request_id), 'status': 'expired'},
                        actor,
                    )
                    await _unblock(write, 'request_expired', actor)
            except (TaskNotFound, TaskClosed):
                continue
            expired += 1
        return expired

    async def take_overdue_requests(self) -> list[Row]:
        """Clear ``escalate_at`` of each open request past it, and return
        those requests.

        Each row has the request columns, and the ``short_id``,
        ``ticket_title``, ``owner``, ``assignee_kind``, and ``assignee``
        of its ticket. A request that is taken is not taken again.
        """
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(
                'UPDATE tickets.requests AS r SET escalate_at = NULL'
                ' FROM tickets.tickets AS t'
                " WHERE t.id = r.ticket_id AND t.status <> 'closed'"
                " AND r.status = 'open' AND r.escalate_at <= NOW()"
                ' AND (r.expires_at IS NULL OR r.expires_at > NOW())'
                ' RETURNING r.*, t.short_id, t.title AS ticket_title,'
                ' t.owner, t.assignee_kind, t.assignee'
            )
            return await cursor.fetchall()

    async def append_events(
        self,
        organization_id: str,
        short_id: str,
        events: list[NewEvent],
        session_id: uuid.UUID | None,
    ) -> tuple[Row, list[Row], list[uuid.UUID]]:
        """Write harness events; return the task, the events written,
        and the ids of the duplicates.

        An event whose ``event_id`` the task already has, or that comes
        earlier in the batch, is a duplicate. It is skipped before it
        takes a seq, so the sequence stays without gaps. A
        ``phase.changed`` event that is written also sets the ``phase``
        of the task.

        Raises:
            TaskNotFound: No such task.
            TaskClosed: The task is closed.
            SessionNotFound: The task has no such session.
            SessionClosed: The session is closed.
            EventIdConflict: Another task has an event with an id.

        """
        try:
            async with self._write(organization_id, short_id) as write:
                if session_id is not None:
                    await _open_session(
                        write.conn, write.task['id'], session_id
                    )
                cursor = await write.conn.execute(
                    'SELECT event_id FROM tickets.events'
                    ' WHERE ticket_id = %s AND event_id = ANY(%s)',
                    (write.task['id'], [event.event_id for event in events]),
                )
                seen: set[uuid.UUID] = {
                    row[0] for row in await cursor.fetchall()
                }
                written: list[Row] = []
                duplicates: list[uuid.UUID] = []
                phase: str | None = None
                for event in events:
                    if event.event_id in seen:
                        duplicates.append(event.event_id)
                        continue
                    seen.add(event.event_id)
                    written.append(
                        await write.event(
                            event.type,
                            event.payload,
                            event.actor,
                            event_id=event.event_id,
                            session_id=session_id,
                            schema_version=event.schema_version,
                            at=event.at,
                        )
                    )
                    if event.type == 'phase.changed':
                        phase = event.payload['phase']
                if phase is not None:
                    await write.update({'phase': phase})
        except psycopg.errors.UniqueViolation as err:
            if err.diag.constraint_name != 'events_event_id_key':
                raise
            raise EventIdConflict(short_id) from err
        return write.task, written, duplicates

    async def report_check(
        self,
        organization_id: str,
        short_id: str,
        payload: Row,
        actor: Actor,
    ) -> Row:
        """Write a ``check.reported`` event, and return it. The ticket can
        be closed: a deploy that closed it can still fail its checks
        (:meth:`waits_for_facts`). When the log of the ticket is archived,
        the event goes after the archived events, as in
        :meth:`reply_changed`.

        Raises:
            TaskNotFound: No such task.

        """
        async with self._write(
            organization_id, short_id, closed=None
        ) as write:
            if write.task['log_archived_at'] is not None:
                await write.update(
                    {
                        'log_archived_at': None,
                        'archived_seq': write.task['last_seq'],
                    }
                )
            return await write.event('check.reported', payload, actor)

    async def expire_checks(self) -> int:
        """Report each ``pending`` check with no result in time as failed,
        with ``timed_out``, and return the number. The workflow that
        started it probably stopped. The check still holds the promotions
        of the ticket, but it does not send the ticket back. A result that
        comes later replaces it."""
        limits = {
            'default': check_step.DEFAULT_TIMEOUT_MINUTES,
            'most': check_step.MAX_TIMEOUT_MINUTES,
        }
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                _EXPIRED_CHECKS + ' ORDER BY e.at LIMIT 500', limits
            )
            found = await cursor.fetchall()
        expired = 0
        for organization_id, short_id, seq, _ in found:
            try:
                async with self._write(
                    organization_id, short_id, closed=None
                ) as write:
                    # The result can come before the lock.
                    cursor = await write.conn.execute(
                        _EXPIRED_CHECKS
                        + ' AND e.ticket_id = %(id)s AND e.seq = %(seq)s',
                        {**limits, 'id': write.task['id'], 'seq': seq},
                    )
                    row = await cursor.fetchone()
                    if row is None:
                        continue
                    payload = {
                        **row[3],
                        'verdict': 'fail',
                        'timed_out': True,
                    }
                    payload.pop('timeout_minutes', None)
                    await write.event('check.reported', payload, IMBI)
                    expired += 1
            except TaskNotFound:
                continue
            except Exception:  # the next round tries again
                LOGGER.exception('No expiry of a check of %s', short_id)
        return expired

    async def open_request(
        self,
        organization_id: str,
        short_id: str,
        request: NewRequest,
        actor: Actor,
    ) -> tuple[Row, Row, bool]:
        """Open a request, write ``request.opened``, and block the task.

        Return the task, the request, and whether the request is new. A
        repeat with the same ``request_key`` returns the first request
        of the task. A ``held`` task stays ``held``.

        Raises:
            TaskNotFound: No such task.
            TaskClosed: The task is closed.
            SessionNotFound: The task has no such session.
            SessionClosed: The session is closed.
            RequestKeyConflict: The request with the key has other
                ``artifact_digests``. Changed digests need a new request
                (I3).

        """
        async with self._write(organization_id, short_id) as write:
            task = write.task
            if request.request_key is not None:
                # Two opens with one key wait for the same task lock.
                existing = await _fetch_one(
                    write.conn,
                    'SELECT * FROM tickets.requests'
                    ' WHERE ticket_id = %s AND request_key = %s',
                    (task['id'], request.request_key),
                )
                if existing is not None:
                    if existing['artifact_digests'] != (
                        request.artifact_digests
                    ):
                        raise RequestKeyConflict(request.request_key)
                    return task, existing, False
            if request.session_id is not None:
                await _open_session(write.conn, task['id'], request.session_id)
            row = await _fetch_one(
                write.conn,
                'INSERT INTO tickets.requests (id, ticket_id,'
                ' session_id, kind, title, why, options, artifacts,'
                ' artifact_digests, expires_at, request_key,'
                ' escalate_at, escalation, answerer_kind, answerer)'
                ' VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,'
                ' NOW() + %s::interval, %s, %s, %s)'
                ' RETURNING *',
                (
                    uuid.uuid4(),
                    task['id'],
                    request.session_id,
                    request.kind,
                    request.title,
                    request.why,
                    _jsonb(request.options),
                    _jsonb(request.artifacts),
                    request.artifact_digests,
                    request.expires_at,
                    request.request_key,
                    # NOW() + NULL is NULL: no escalation.
                    request.escalate_after,
                    _jsonb(request.escalation),
                    request.answerer_kind,
                    request.answerer,
                ),
            )
            if row is None:  # pragma: no cover - RETURNING yields a row
                raise RuntimeError('request insert returned no row')
            await write.event(
                'request.opened',
                {
                    'request_id': str(row['id']),
                    'kind': request.kind,
                    'title': request.title,
                    'why': request.why,
                    'options': request.options,
                    'artifacts': request.artifacts,
                    'artifact_digests': request.artifact_digests,
                    'expires_at': (
                        None
                        if request.expires_at is None
                        else request.expires_at.isoformat()
                    ),
                    'answerer_kind': request.answerer_kind,
                    'answerer': request.answerer,
                },
                actor,
                session_id=request.session_id,
            )
            # Only a release moves a held ticket on.
            if task['status'] not in ('blocked', 'held'):
                await _set_status(write, 'blocked', 'request_opened', actor)
        return write.task, row, True

    async def resolve_request(
        self,
        organization_id: str,
        short_id: str,
        request_id: uuid.UUID,
        resolution: Resolution,
        actor: Actor,
    ) -> tuple[Row, Row, bool]:
        """Resolve an open request and write ``request.resolved``.

        Return the task, the request, and whether this call resolved
        it. The same actor that sends the same resolution again gets the
        request back unchanged (I4). When no open request remains, a
        ``blocked`` task goes back to ``running`` if a session is open,
        whatever the control value; with no session open, it goes
        to ``queued`` (``paused`` when the control value is ``pause``).

        Raises:
            TaskNotFound: No such task.
            TaskClosed: The task is closed.
            RequestNotFound: The task has no such request.
            RequestNotOpen: Another resolution, or the request expired.
            ResolutionInvalid: The status does not fit the kind.
            DigestMismatch: An approval of other digests (I3).

        """
        async with self._write(organization_id, short_id) as write:
            task = write.task
            request = await _fetch_one(
                write.conn,
                'SELECT * FROM tickets.requests'
                ' WHERE id = %s AND ticket_id = %s FOR UPDATE',
                (request_id, task['id']),
            )
            if request is None:
                raise RequestNotFound(str(request_id))
            if request['status'] != 'open':
                stored: Row = request['resolution'] or {}
                if (
                    request['resolved_by'] == actor.id
                    and request['status'] == resolution.status
                    and stored.get('answer') == resolution.answer
                    and stored.get('constraints') == resolution.constraints
                    and (
                        resolution.status != 'approved'
                        or sorted(stored.get('artifact_digests') or [])
                        == sorted(resolution.artifact_digests or [])
                    )
                ):
                    return task, request, False
                raise RequestNotOpen(request)
            now = datetime.datetime.now(datetime.UTC)
            if request['expires_at'] is not None and (
                request['expires_at'] <= now
            ):
                raise RequestNotOpen(request)
            if not await _may_answer(write.conn, task, request, actor):
                raise NotAnswerer(str(request_id))
            if resolution.status not in _RESOLVED_STATUSES[request['kind']]:
                raise ResolutionInvalid(
                    f'a {request["kind"]} request cannot be '
                    f'{resolution.status}'
                )
            if resolution.status == 'approved' and sorted(
                resolution.artifact_digests or []
            ) != sorted(request['artifact_digests'] or []):
                raise DigestMismatch(str(request_id))
            record: Row = {
                'answer': resolution.answer,
                'constraints': resolution.constraints,
                'artifact_digests': (
                    request['artifact_digests']
                    if resolution.status == 'approved'
                    else None
                ),
                'channel': actor.channel,
            }
            request = await _fetch_one(
                write.conn,
                'UPDATE tickets.requests SET status = %s,'
                ' resolved_by = %s, resolved_at = %s, resolution = %s'
                ' WHERE id = %s RETURNING *',
                (
                    resolution.status,
                    actor.id,
                    now,
                    pg_json.Jsonb(record),
                    request_id,
                ),
            )
            if request is None:  # pragma: no cover - the row is locked
                raise RequestNotFound(str(request_id))
            await write.event(
                'request.resolved',
                {
                    'request_id': str(request_id),
                    'kind': request['kind'],
                    'status': resolution.status,
                    'resolved_by': actor.id,
                    **record,
                },
                actor,
            )
            await _unblock(write, 'request_resolved', actor)
        return write.task, request, True

    async def request_to_person(
        self,
        organization_id: str,
        short_id: str,
        request_id: uuid.UUID,
        actor: Actor,
        *,
        only_from: AnswererKind,
        reason: str | None = None,
    ) -> tuple[Row, Row] | None:
        """Give an open request that goes to ``only_from`` to the person
        in the approver role of the initiative, else to the person on
        the ticket, with ``request.rerouted`` and why (``reason``).
        Return the task and the request as they are now; ``None`` when
        it did not change."""
        async with self._write(organization_id, short_id) as write:
            person = None
            if write.task['initiative_id'] is not None:
                found = await _fetch_one(
                    write.conn,
                    'SELECT approval, roles FROM tickets.initiatives'
                    ' WHERE organization_id = %s AND id = %s',
                    (organization_id, write.task['initiative_id']),
                )
                if found is not None:
                    person = role_person(found['approval'], found['roles'])
            kind = None if person is None else 'person'
            request = await _fetch_one(
                write.conn,
                'UPDATE tickets.requests'
                ' SET answerer_kind = %s, answerer = %s'
                " WHERE id = %s AND ticket_id = %s AND status = 'open'"
                ' AND (expires_at IS NULL OR expires_at > NOW())'
                ' AND answerer_kind = %s RETURNING *',
                (kind, person, request_id, write.task['id'], only_from),
            )
            if request is None:
                return None
            await write.event(
                'request.rerouted',
                {
                    'request_id': str(request_id),
                    'answerer_kind': kind,
                    'answerer': person,
                    'reason': reason,
                },
                actor,
            )
        # The task as the event left it.
        return write.task, request

    async def request_approver(
        self, task: Row, approval: Row, roles: Row
    ) -> HandOff | None:
        """Who answers a request of the agent of ``task`` by the
        approval setting ``approval``; see :func:`approver`."""
        async with self._pool.connection() as conn:
            return await approver(conn, task, approval, roles)

    async def report_usage(
        self,
        organization_id: str,
        short_id: str,
        usage: Usage,
        prices: dict[str, decimal.Decimal | None] | None,
        *,
        actor: Actor,
        system: Actor,
        ai_model_id: str | None = None,
        spend_cap: decimal.Decimal | None = None,
    ) -> tuple[Row, Row, bool]:
        """Record a usage report; return the task, the ledger row, and
        whether the row is new.

        The ledger row keeps the prices used and the AIModel id of them,
        and the task totals change in the same transaction. When the
        cost total passes the budget, the task closes with
        ``exceeded_ceiling`` (reason ``budget``). When the month-to-date
        spend of the AIModel reaches ``spend_cap``, it closes with
        reason ``spend_cap``. A repeat with the same
        idempotency key returns the first row, even when the first report
        closed the task.

        Raises:
            TaskNotFound: No such task.
            TaskClosed: The task is closed.
            SessionNotFound: The task has no such session.
            SessionClosed: The session is closed.
            WrongAssigneeKind: The task is a person ticket.

        """
        repeat = await self._usage_repeat(
            organization_id, short_id, usage.idempotency_key
        )
        if repeat is not None:
            return *repeat, False
        try:
            async with self._write(organization_id, short_id) as write:
                task = write.task
                # Two reports with one key wait for the same task lock.
                existing = await _ledger_row(
                    write.conn, task['id'], usage.idempotency_key
                )
                if existing is not None:
                    return task, existing, False
                if task['assignee_kind'] == 'person':
                    raise WrongAssigneeKind(short_id)
                if usage.session_id is not None:
                    await _open_session(
                        write.conn, task['id'], usage.session_id
                    )
                counts: dict[str, int | None] = {
                    count_column: getattr(usage, count_column)
                    for count_column, _price_column in spend.TOKEN_PRICES
                }
                cost = spend.usage_cost(counts, prices)
                row = await _fetch_one(
                    write.conn,
                    'INSERT INTO tickets.budget_ledger (id, ticket_id,'
                    ' session_id, idempotency_key, model_id, tokens_in,'
                    ' tokens_out, cache_read_tokens, cache_write_tokens,'
                    ' cache_write_1h_tokens, input_cost_per_million,'
                    ' output_cost_per_million, cache_read_cost_per_million,'
                    ' cache_write_cost_per_million,'
                    ' cache_write_1h_cost_per_million, cost, ai_model_id)'
                    ' VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,'
                    ' %s, %s, %s, %s, %s, %s) RETURNING *',
                    (
                        uuid.uuid4(),
                        task['id'],
                        usage.session_id,
                        usage.idempotency_key,
                        usage.model_id,
                        *counts.values(),
                        *(
                            None if prices is None else prices[price_column]
                            for _count, price_column in spend.TOKEN_PRICES
                        ),
                        cost,
                        ai_model_id,
                    ),
                )
                if row is None:  # pragma: no cover - RETURNING yields a row
                    raise RuntimeError('ledger insert returned no row')
                write.ledger.append(row)
                totals: Row = {
                    column: task[column] + (count or 0)
                    for column, count in counts.items()
                }
                totals['cost_total'] = task['cost_total'] + (cost or 0)
                budget: decimal.Decimal | None = task['budget']
                remaining = (
                    None if budget is None else budget - totals['cost_total']
                )
                await write.event(
                    'usage.reported',
                    {
                        'report_id': str(row['id']),
                        'model_id': usage.model_id,
                        **counts,
                        'cost': None if cost is None else str(cost),
                        'budget_remaining': (
                            None if remaining is None else str(remaining)
                        ),
                        **(
                            {'message_id': usage.message_id}
                            if usage.message_id is not None
                            else {}
                        ),
                    },
                    actor,
                    session_id=usage.session_id,
                )
                await write.update(totals)
                if remaining is not None and remaining < 0:
                    await _close(write, 'exceeded_ceiling', 'budget', system)
                # ponytail: concurrent reports of other tasks can each see
                # the spend under the cap, so the spend can go over the cap
                # by the cost of the calls in flight. Lock the AIModel id
                # if that overshoot is too large.
                elif (
                    await llm_resolve.over_cap(
                        write.conn, ai_model_id, spend_cap
                    )
                    is not None
                ):
                    await _close(
                        write, 'exceeded_ceiling', 'spend_cap', system
                    )
        except TaskClosed:
            repeat = await self._usage_repeat(
                organization_id, short_id, usage.idempotency_key
            )
            if repeat is None:
                raise
            return *repeat, False
        return write.task, row, True

    async def _usage_repeat(
        self, organization_id: str, short_id: str, key: str
    ) -> tuple[Row, Row] | None:
        """Return the task and its ledger row with ``key``, if any."""
        async with self._pool.connection() as conn:
            task = await _fetch_one(
                conn,
                _SELECT_TASKS
                + ' WHERE organization_id = %s AND short_id = %s',
                (organization_id, short_id),
            )
            if task is None:
                raise TaskNotFound(short_id)
            row = await _ledger_row(conn, task['id'], key)
        return None if row is None else (task, row)

    @_retry_deadlock
    async def set_outcome(
        self,
        organization_id: str,
        short_id: str,
        outcome: Outcome,
        reason: str | None,
        actor: Actor,
        structured_output: Row | None = None,
        *,
        attempt: int | None = None,
        agent_id: str | None = None,
        session_id: uuid.UUID | None = None,
    ) -> Row:
        """Close the task with ``outcome``; see :func:`_close`.

        Keep the ``structured_output`` that the agent returned, if any.
        With ``attempt``, the write applies only while the claim of
        ``attempt`` is the claim of the current attempt of the chain, as
        in :meth:`~imbi.api.harness.store.HarnessStore.pin_model`. The
        check locks the chain row, so an attempt increment waits until
        the close commits.

        With ``agent_id``, the write applies only while the task is
        assigned to that agent. A task that went to a person (for
        example as ``needs_review``) after the caller read it does not
        close. In a process, the agent must have an open session to
        finish a stage: else a repeat of the call finishes the next one,
        and :func:`_worked` does not see its work. With ``session_id``,
        that session must be open, for each outcome: the same agent can
        have the next stage.

        Raises:
            TaskNotFound: No such task.
            TaskClosed: The task is closed, or it is not assigned to
                ``agent_id``.
            SessionNotFound: The task has no such session.
            SessionClosed: See above.
            AttemptStale: ``attempt`` is not the current attempt.

        """
        async with self._write(organization_id, short_id) as write:
            if agent_id is not None and (
                write.task['assignee_kind'] != 'agent'
                or str(write.task['agent_id']) != str(agent_id)
            ):
                raise TaskClosed(short_id)
            if attempt is not None:
                cursor = await write.conn.execute(
                    'SELECT 1 FROM harness.claims k JOIN harness.chains c'
                    ' ON c.root_ticket_id = k.chain_id'
                    ' AND c.attempt = k.attempt'
                    ' WHERE k.ticket_id = %s AND k.attempt = %s'
                    ' FOR SHARE OF c',
                    (write.task['id'], attempt),
                )
                if await cursor.fetchone() is None:
                    raise AttemptStale(short_id)
            if agent_id is not None and await _process(write) is not None:
                if session_id is not None:
                    await _open_session(
                        write.conn, write.task['id'], session_id
                    )
                elif outcome in DONE_OUTCOMES and not await _session_open(
                    write.conn, write.task['id']
                ):
                    raise SessionClosed(short_id)
            decided = write.task['deciding']
            await _close(
                write, outcome, reason, actor, output=structured_output
            )
            # Not a decision of a process: its event has it.
            if structured_output is not None and not decided:
                await write.update(
                    {'structured_output': _jsonb(structured_output)}
                )
        return write.task

    async def set_person_status(
        self,
        organization_id: str,
        short_id: str,
        status: Status,
        actor: Actor,
        *,
        outcome: PersonOutcome | None = None,
        reason: str | None = None,
    ) -> Row:
        """Move a person ticket to ``status``; see
        :meth:`set_person_status_changed`."""
        row, _ = await self.set_person_status_changed(
            organization_id,
            short_id,
            status,
            actor,
            outcome=outcome,
            reason=reason,
        )
        return row

    @_retry_deadlock
    async def set_person_status_changed(
        self,
        organization_id: str,
        short_id: str,
        status: Status,
        actor: Actor,
        *,
        outcome: PersonOutcome | None = None,
        reason: str | None = None,
    ) -> tuple[Row, bool]:
        """Move a person ticket to ``status`` (ADR 0028). Return the
        row, and whether this write changed it (read under the lock).

        ``closed`` closes it with ``outcome`` from every status; see
        :func:`_close`. Other moves follow :data:`PERSON_TRANSITIONS`
        and write ``state.changed`` with the reason ``started``,
        ``blocked``, ``unblocked``, or ``review_requested`` (a move to
        ``needs_review``, as a hand-off for review writes, with no
        outcome), and ``reason`` as ``note``. A move to the current
        status changes nothing.

        Raises:
            TaskNotFound: No such task.
            TaskClosed: The task is closed.
            WrongAssigneeKind: The task is an agent ticket.
            TransitionInvalid: The move is not in
                :data:`PERSON_TRANSITIONS`.
            stages.GateOpen: The ticket waits for its approver.

        """
        changed = True
        async with self._write(organization_id, short_id) as write:
            task = write.task
            if task['assignee_kind'] != 'person':
                raise WrongAssigneeKind(short_id)
            if status == 'closed' and outcome is not None:
                await _close(write, outcome, reason, actor)
            elif task['status'] in PERSON_TRANSITIONS.get(status, ()):
                if await _at_gate(write):
                    raise stages.GateOpen('the stage waits for its approver')
                if status == 'in_progress':
                    await backlog_order.start(write.conn, task)
                code = 'started'
                if status == 'blocked':
                    code = 'blocked'
                elif status == 'needs_review':
                    code = 'review_requested'
                elif task['status'] == 'blocked':
                    code = 'unblocked'
                await write.event(
                    'state.changed',
                    {
                        'from': task['status'],
                        'to': status,
                        'reason': code,
                        'note': reason,
                    },
                    actor,
                )
                await write.update({'status': status})
            elif task['status'] != status:
                raise TransitionInvalid(short_id, task['status'], status)
            else:
                changed = False
        return write.task, changed

    @_retry_deadlock
    async def reopen(
        self,
        organization_id: str,
        short_id: str,
        reason: str,
        actor: Actor,
        to: HandOff,
        *,
        roles_read: Row | None = None,
        check: abc.Callable[[Row], bool] | None = None,
    ) -> Row:
        """Reopen a closed ticket (ADR 0028).

        Clear the outcome and ``closed_at``, write ``reopened`` with the
        old outcome and ``reason``, and ``state.changed``. ``to`` is the
        assignee of either kind, also when it does not change, as in a
        handoff: an agent at the version and the platform configuration
        that it has now, whose task budget caps the budget of the
        ticket. A person ticket
        returns to ``open``, an agent ticket to ``queued``, or to
        ``held`` when a gating prerequisite holds it. The reopen starts
        a new agent period, as a handoff does: the task timeout counts
        from the first session after it (``period_started_at``).

        The ticket starts a new chain (``chain_id`` is its id), so a
        reopened child can be claimed. When it is an agent ticket and
        its chain row is ``done``, the row returns to ``queued`` with a
        new attempt. An archived log is not archived after this:
        ``archived_seq`` keeps the last seq that only ClickHouse has.

        Raises:
            TaskNotFound: No such task.
            TaskOpen: The task is not closed.
            ReopenRefused: A swarm run made the ticket, the chain of the
                ticket is pinned, or the workflow runs of an earlier
                change, comment, or custom field change have not all
                started.
            RolesChanged: ``roles_read`` is given and the task has other
                :func:`effective_roles` now.
            TaskChanged: ``check`` returns false for the locked row.

        """
        async with self._write(
            organization_id, short_id, closed=True
        ) as write:
            task = write.task
            await _check_roles(write, roles_read)
            if check is not None and not check(task):
                raise TaskChanged(short_id)
            if not reopens(task['origin_kind']):
                raise ReopenRefused(short_id, 'swarm_ticket')
            cursor = await write.conn.execute(
                'SELECT EXISTS (SELECT 1 FROM tickets.trigger_outbox'
                ' WHERE ticket_id = %s'
                ' UNION ALL SELECT 1 FROM tickets.comment_outbox'
                ' WHERE ticket_id = %s'
                ' UNION ALL SELECT 1 FROM tickets.fields_outbox'
                ' WHERE ticket_id = %s)',
                (task['id'],) * 3,
            )
            row = await cursor.fetchone()
            if row and row[0]:
                raise ReopenRefused(short_id, 'triggers_pending')
            # A chain never changes while a runner holds it. The lock
            # makes a claim of the chain wait for this change.
            if await _chain_state(write.conn, task) in PINNED_CHAIN_STATES:
                raise ReopenRefused(short_id, 'chain_pinned')
            if task['initiative_id'] is not None:
                try:
                    await _lock_active(write.conn, task['initiative_id'])
                except InitiativeClosed:
                    raise ReopenRefused(
                        short_id, 'initiative_closed'
                    ) from None
            # The ticket starts a new chain at attempt 1, so a claim of
            # it in its old chain has the key of its next claim.
            await write.conn.execute(
                'DELETE FROM harness.claims WHERE ticket_id = %s',
                (task['id'],),
            )
            changes: Row = {
                'outcome': None,
                'outcome_reason': None,
                'closed_at': None,
                'control': 'run',
                'acknowledged_at': None,
                'acknowledged_by': None,
                'chain_id': task['id'],
                'period_started_at': datetime.datetime.now(datetime.UTC),
                'runner_lost_count': 0,
                **await _assignee_columns(write.conn, task, to),
            }
            payload: Row = {
                'outcome': task['outcome'],
                'outcome_reason': task['outcome_reason'],
                'reason': reason,
            }
            before, after = _assignee_of(task), _assignee_of(changes)
            if before != after:
                payload['assignee'] = {'from': before, 'to': after}
                if to.note:
                    payload['note'] = to.note
                payload.update(_quiet(to))
            if task['log_archived_at'] is not None:
                changes['log_archived_at'] = None
                changes['archived_seq'] = task['last_seq']
            agent = to.assignee_kind == 'agent'
            status: Status = 'queued' if agent else 'open'
            await write.event('reopened', payload, actor)
            await write.event(
                'state.changed',
                {'from': 'closed', 'to': status, 'reason': 'reopened'},
                actor,
            )
            await write.update({**changes, 'status': status})
            if agent:
                await _queue_done_chain(write.conn, task['id'])
            await _sync_gate(write, actor)
            # The process can have changed while the ticket was closed.
            await _set_deciding(write, False)
            if process := await _process(write):
                table = process['stages']
                at = stages.index(table, stages.current(task))
                if (
                    at < 0
                    or stages.is_gate(table[at])
                    # Not the last stage: that closes the ticket again.
                    or (stages.passes(table[at]) and at + 1 < len(table))
                ):
                    # It did not start yet, or the gate still waits.
                    await _enter(write, process, max(at, 0), actor, reason)
        return write.task

    async def handed_off(
        self, organization_id: str, short_id: str, session_id: uuid.UUID
    ) -> Row | None:
        """Return the ticket when the session handed it to a person (the
        session closed with the reason ``handed_off``) and it is still a
        person ticket; else ``None``."""
        async with self._pool.connection() as conn:
            return await _fetch_one(
                conn,
                _SELECT_TASKS + ' JOIN tickets.sessions AS s'
                ' ON s.ticket_id = t.id AND s.id = %s'
                " AND s.close_reason = 'handed_off'"
                ' WHERE t.organization_id = %s AND t.short_id = %s'
                " AND t.assignee_kind = 'person'",
                (session_id, organization_id, short_id),
            )

    async def hand_off(
        self,
        organization_id: str,
        short_id: str,
        to: HandOff,
        actor: Actor,
        *,
        session_id: uuid.UUID | None = None,
        roles_read: Row | None = None,
        check: abc.Callable[[Row], bool] | None = None,
    ) -> Row:
        """Give the ticket to another assignee; see
        :meth:`hand_off_changed`. Return the new row."""
        row, _ = await self.hand_off_changed(
            organization_id,
            short_id,
            to,
            actor,
            session_id=session_id,
            roles_read=roles_read,
            check=check,
        )
        return row

    async def hand_off_changed(
        self,
        organization_id: str,
        short_id: str,
        to: HandOff,
        actor: Actor,
        *,
        session_id: uuid.UUID | None = None,
        roles_read: Row | None = None,
        check: abc.Callable[[Row], bool] | None = None,
    ) -> tuple[Row, bool]:
        """Give the ticket to another assignee (ADR 0028).

        Return the new row, and whether the write changed the ticket: a
        hand-off to the assignee that the locked row has writes nothing,
        except to a person with a ``note`` and ``notify``: that writes
        ``handed_off`` with the same ``from`` and ``to``, and changes no
        column, so the person gets the handoff message.

        A change of kind writes ``handed_off`` and changes the status in
        the same write: ``held`` stays ``held``, every other status
        becomes ``open`` (to a person) or ``queued`` (to an agent). The
        control value goes back to ``run``. Each open request closes as
        ``withdrawn`` with a ``request.withdrawn`` event. To an agent,
        the agent columns are set; the budget becomes the lower of the
        budget of the ticket and ``to.budget`` (the task budget of the
        agent), and the cost total stays, so the budget counts every
        agent period. A ``done`` chain goes back to
        ``queued`` with a new attempt, so that a runner claims the
        ticket. From a person to another person, only ``assignee``
        changes, with ``assignee.changed``.

        Without ``session_id``, the handoff is refused while a session is
        open or the chain is pinned, except from a person to a person: no
        agent works the ticket then. An agent target gets the platform
        configuration that the organization has now. With
        ``session_id``, the agent of that open session hands its own
        ticket to a person: its sessions
        close (reason ``handed_off``) in the same write, and the runner
        keeps the chain.

        Raises:
            TaskNotFound: No such task.
            TaskClosed: The task is closed.
            SessionNotFound: The task has no such session.
            SessionClosed: The session is closed.
            SessionOpen: A session is open.
            ChainPinned: A runner holds the chain.
            WrongAssigneeKind: An agent ticket goes to an agent.
            CancelPending: A cancel waits for the harness.
            RolesChanged: ``roles_read`` is given and the task has other
                :func:`effective_roles` now.
            TaskChanged: ``check`` returns false for the locked row.
            stages.GateOpen: The ticket waits for an approver, and ``to``
                is not the approver.

        """
        async with self._write(organization_id, short_id) as write:
            task = write.task
            await _check_roles(write, roles_read)
            if check is not None and not check(task):
                raise TaskChanged(short_id)
            if to.assignee_kind == 'agent' == task['assignee_kind']:
                raise WrongAssigneeKind(short_id)
            if task['control'] == 'cancel':
                raise CancelPending(short_id)
            if session_id is not None:
                await _open_session(write.conn, task['id'], session_id)
                await _close_sessions(write, 'handed_off', actor)
            elif 'agent' in (task['assignee_kind'], to.assignee_kind):
                # Only a change that involves an agent waits for it.
                if await _session_open(write.conn, task['id']):
                    raise SessionOpen(short_id)
                if await _chain_state(write.conn, task) in PINNED_CHAIN_STATES:
                    raise ChainPinned(short_id)
            if at := await _at_gate(write):
                await _to_approver(write, *at, to, actor)
            elif to.assignee_kind == task['assignee_kind']:
                if to.assignee != task['assignee']:
                    await write.event(
                        'assignee.changed',
                        {
                            'from': task['assignee'],
                            'to': to.assignee,
                            'note': to.note,
                            **_quiet(to),
                        },
                        actor,
                    )
                    await write.update(
                        {
                            'assignee': to.assignee,
                            'return_step': to.return_step,
                            'progress_note': None,
                        }
                    )
                elif _tells_holder(to):
                    # The holder is told the note: the event schedules
                    # the handoff message, and nothing else changes.
                    await write.event(
                        'handed_off',
                        {
                            'from': _assignee_of(task),
                            'to': _assignee_of(task),
                            'note': to.note,
                        },
                        actor,
                    )
            else:
                await _hand_off(write, to, actor)
        # Every change of the hand-off writes an event.
        return write.task, bool(write.events)

    async def initiative_for_new(
        self,
        organization_id: str,
        *,
        initiative: str | None,
        parent: str | None,
    ) -> tuple[str | None, bool]:
        """Return the key of the initiative that a new ticket with this
        initiative, or under this parent, gets, and whether it has a
        process."""
        if initiative is None and parent is None:
            return None, False
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT key,' + _IN_FORCE + ' FROM tickets.initiatives'  # noqa: S608
                ' WHERE organization_id = %(org)s AND CASE'
                ' WHEN %(parent)s::text IS NULL THEN key = %(key)s'
                ' ELSE id = (SELECT initiative_id FROM tickets.tickets'
                ' WHERE organization_id = %(org)s'
                ' AND short_id = %(parent)s) END',
                {
                    'org': organization_id,
                    'key': initiative,
                    'parent': parent,
                },
            )
            row = await cursor.fetchone()
        return (row[0], bool(row[1])) if row else (None, False)

    @_retry_deadlock
    async def move_stage(
        self,
        organization_id: str,
        short_id: str,
        stage: str,
        note: str | None,
        actor: Actor,
        *,
        check: abc.Callable[[Row], bool] | None = None,
        pm: bool = False,
    ) -> Row:
        """Move the ticket to another stage of its process, and hand it
        to the holder of that stage with ``note``. A move to the stage
        that it has changes nothing. ``pm``: the PM agent moves it, with
        the rules of :func:`stages.check_pm_move`.

        Raises:
            TaskNotFound: No such task.
            TaskClosed: The task is closed.
            TaskChanged: ``check`` returns false for the locked row.
            StageChanged: The ticket follows no process.
            stages.StageRefused: The process does not permit the move.
            SessionOpen: An agent works the ticket.
            CancelPending: A cancel waits for the harness.

        """
        async with self._write(organization_id, short_id) as write:
            if check is not None and not check(write.task):
                raise TaskChanged(short_id)
            process = await _process(write)
            if process is None:
                raise StageChanged(short_id)
            await _request_move(write, process, stage, note, actor, pm=pm)
        return write.task

    @_retry_deadlock
    async def decide_stage(
        self,
        organization_id: str,
        short_id: str,
        stage: str,
        decision: stages.Decision,
        note: str | None,
        actor: Actor,
        *,
        override: bool = False,
    ) -> Row:
        """Decide a gate as the person in its role. With ``override``, the
        caller checked that an administrator decides in place of the role.

        Raises:
            TaskNotFound: No such task.
            TaskClosed: The task is closed.
            StageChanged: The ticket does not wait at the gate ``stage``.
            NotApprover: The actor does not hold the role.
            SessionOpen: An agent works the ticket.
            CancelPending: A cancel waits for the harness.
            TicketHeld: A yes, but a prerequisite holds the ticket.

        """
        async with self._write(organization_id, short_id) as write:
            at = await _at_gate(write)
            if at is None or stages.current(write.task) != stage:
                raise StageChanged(short_id)
            if not override and not (
                actor.kind == 'human' and _approves(write.task, *at, actor.id)
            ):
                raise NotApprover(short_id)
            if decision == 'yes' and write.task['status'] == 'held':
                raise TicketHeld(short_id)
            await _check_idle(write)
            await _decide(write, *at, decision, note, actor, override=override)
        return write.task

    async def restage(
        self,
        organization_id: str,
        initiative_id: uuid.UUID,
        before: Row,
        actor: Actor,
    ) -> None:
        """Apply a change of the process to the open tickets of the
        initiative. ``before`` is its row before the change. A ticket keeps
        its stage. When the stage is gone, it goes to the nearest earlier
        one. When the gate that it waits at changed, it goes to the new
        approver.

        A ticket that an interrupted call left has an unknown stage, so it
        is before each gate."""
        # ponytail: one transaction per ticket, in the request, as in
        # cancel_initiative.
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT short_id FROM tickets.tickets'
                ' WHERE organization_id = %s AND initiative_id = %s'
                " AND status <> 'closed' ORDER BY created_at, id",
                (organization_id, initiative_id),
            )
            found = await cursor.fetchall()
        for (short_id,) in found:
            try:
                await self._restage(
                    organization_id, short_id, initiative_id, before, actor
                )
            except TaskNotFound, TaskClosed:
                continue
            except Exception:
                # The table is saved. The gates hold without this.
                LOGGER.exception('Ticket %s did not get its stage', short_id)

    @_retry_deadlock
    async def _restage(
        self,
        organization_id: str,
        short_id: str,
        initiative_id: uuid.UUID,
        before: Row,
        actor: Actor,
    ) -> None:
        async with self._write(organization_id, short_id) as write:
            if write.task['initiative_id'] != initiative_id:
                return
            process = await _process(write)
            if process is None or before['record_only']:
                # The next round of the facts starts from the beginning.
                await write.update({'facts': None})
            if process is None:
                await _set_deciding(write, False)
                return
            if before['record_only']:
                before = {**before, 'stages': []}  # It had no process.
            table = process['stages']
            stage = stages.current(write.task)
            at = stages.index(table, stage)
            left = sorted(stages.skipped(table, write.task))
            if len(left) != len(write.task['skipped_gates'] or []):
                names = [table[i]['stage'] for i in left]
                await write.update({'skipped_gates': _jsonb(names)})
            if at < 0:
                at = stages.nearest(before['stages'], process['stages'], stage)
            elif (
                not before['record_only']
                and not stages.passes(process['stages'][at])
                and _gate_of(before, stage) == _gate_of(process, stage)
            ):
                return
            await _enter(write, process, at, actor)

    async def waits_for_facts(
        self,
        closed_by: str = '',
        closed_since: datetime.timedelta = datetime.timedelta(0),
    ) -> list[Row]:
        """Return the open tickets of each process that has a stage that
        waits for a fact, with their pull requests and their table.
        ``told``: the failed deployments that their holders know of.

        Also the tickets that ``closed_by`` closed as done less than
        ``closed_since`` ago and that can reopen: a check can still fail
        after the deploy that closed them."""
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(
                'SELECT t.organization_id, t.short_id, t.initiative_id,'  # noqa: S608
                ' t.origin_kind, t.origin, t.custom_fields, t.facts,'
                ' t.skipped_gates, t.status, t.owner,'
                ' i.stages, i.record_only,' + _PR_URLS + ','
                " ARRAY(SELECT e.payload->>'deployment_id'"
                ' FROM tickets.events AS e WHERE e.ticket_id = t.id'
                " AND e.type = 'stage.deploy_failed') AS told"
                ' FROM tickets.initiatives AS i'
                ' JOIN tickets.tickets AS t ON t.initiative_id = i.id'
                ' AND t.organization_id = i.organization_id'
                " WHERE i.status = 'active'"
                ' AND i.stages @? \'$[*] ? (@.exit == "fact")\''
                " AND (t.status <> 'closed' OR (t.status = 'closed'"
                " AND t.outcome = 'done_acted' AND t.closed_at > now() - %s"
                # The last close, not one before a reopen.
                ' AND (SELECT e.actor_id FROM tickets.events AS e'
                " WHERE e.ticket_id = t.id AND e.type = 'outcome.set'"
                ' ORDER BY e.seq DESC LIMIT 1) = %s))',
                (closed_since, closed_by),
            )
            return [
                row
                for row in await cursor.fetchall()
                if follows_process(row['origin_kind'], row['origin'])
                and (row['status'] != 'closed' or reopens(row['origin_kind']))
            ]

    async def gated(self, organization_id: str | None = None) -> list[Row]:
        """Return the tickets of each process with a gate, with their pull
        requests and their table, of one organization or of all. A ticket
        that closed as done has each decision, so it is not here. The
        status of the initiative does not count: its changes still need
        their approval."""
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(
                'SELECT t.id, t.short_id, t.initiative_id,'  # noqa: S608
                ' t.organization_id, t.origin_kind,'
                ' t.origin, t.status, t.custom_fields, t.skipped_gates,'
                ' i.stages,' + _PR_URLS + ' FROM tickets.initiatives AS i'
                ' JOIN tickets.tickets AS t ON t.initiative_id = i.id'
                ' AND t.organization_id = i.organization_id'
                ' WHERE i.organization_id = coalesce(%s, i.organization_id)'
                ' AND NOT i.record_only'
                ' AND i.stages @? \'$[*] ? (@.exit == "decision")\''
                " AND (t.status <> 'closed' OR t.outcome IS NULL"
                ' OR t.outcome <> ALL(%s))',
                (organization_id, list(DONE_OUTCOMES)),
            )
            return [
                row
                for row in await cursor.fetchall()
                if row['pr_urls']
                and follows_process(row['origin_kind'], row['origin'])
            ]

    async def new_pull_request_links(
        self, links: abc.Collection[str], age: datetime.timedelta
    ) -> set[str]:
        """The ``links``, as :func:`url_key` forms, that a ticket added as a
        pull request less than ``age`` ago."""
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT DISTINCT rtrim(lower(url), '/')"
                " FROM tickets.ticket_links WHERE kind = 'pull_request'"
                " AND rtrim(lower(url), '/') = ANY(%s)"
                ' AND added_at > now() - %s',
                (list(links), age),
            )
            return {row[0] for row in await cursor.fetchall()}

    async def decisions(
        self, ticket_ids: abc.Iterable[uuid.UUID]
    ) -> dict[uuid.UUID, Row]:
        """The last decision of each gate of each ticket, by the stage."""
        async with self._pool.connection() as conn:
            # For the same stage, the last one stays.
            cursor = await conn.execute(
                "SELECT ticket_id, jsonb_object_agg(payload->>'stage',"
                ' payload ORDER BY seq) FROM tickets.events'
                " WHERE ticket_id = ANY(%s) AND type = 'stage.decided'"
                ' GROUP BY ticket_id',
                (list(ticket_ids),),
            )
            return dict(await cursor.fetchall())

    @_retry_deadlock
    async def observe_facts(
        self,
        organization_id: str,
        short_id: str,
        initiative_id: uuid.UUID,
        urls: abc.Sequence[str],
        facts: stages.Facts,
        failed: Row | None,
        actor: Actor,
    ) -> None:
        """Move the ticket to where its facts put it
        (:func:`stages.follow`), and tell its holder about a rollback or a
        failed deployment. A gate on the way stays open, and the ticket
        gets its decision before it closes. An initiative that only
        records gets the event of the move and not the move.

        ``urls``: the pull requests that gave the facts. When the ticket
        has others now, the next round finds the facts again. ``failed``:
        the newest deployment of the work to the environment that the
        ticket waits for, when it failed."""
        async with self._write(organization_id, short_id) as write:
            task = write.task
            process = await _fetch_one(
                write.conn,
                'SELECT stages, roles, record_only FROM tickets.initiatives'
                " WHERE id = %s AND status = 'active' FOR SHARE",
                (initiative_id,),
            )
            if process is None or task['initiative_id'] != initiative_id:
                return
            links = await _fetch_one(
                write.conn,
                'SELECT' + _PR_URLS + ' FROM tickets.tickets AS t'
                ' WHERE t.id = %s',
                (task['id'],),
            )
            if set(links['pr_urls'] if links else ()) != set(urls):
                return
            table = process['stages']
            at = stages.place(table, task)
            to = stages.follow(table, at, task['facts'] or (), facts)
            await write.update({'facts': _jsonb(stages.true_keys(facts))})
            gates = [
                i
                for i in range(max(at, 0), to or 0)
                if stages.is_gate(table[i])
            ]
            if to is not None:
                fact = stages.fact_key(table[to - 1 if to > at else to])
                observed = {
                    'fact': fact,
                    'from': stages.current(task),
                    'to': table[to]['stage'] if to < len(table) else None,
                    'gates': [table[i]['stage'] for i in gates],
                    'record_only': process['record_only'],
                    'rollback': to <= at,
                    # The fact does not apply to the projects of the work.
                    'fallback': facts.get(fact or '') is False,
                }
                # The ticket of an initiative that only records stays, so
                # each round finds the same move.
                if not (
                    process['record_only']
                    and await _last_observed(write.conn, task['id'])
                    == observed
                ):
                    await write.event('stage.observed', observed, actor)
            if process['record_only']:
                return
            if (
                failed
                and 0 <= at < len(table)
                and failed['environment'] == table[at].get('environment')
            ):
                await _tell_failed(write, failed, actor)
            if to is None:
                return
            if to <= at:
                note = (
                    f'A rollback: the work is not in {table[to]["stage"]} now.'
                )
                await _enter(write, process, to, actor, note)
                return
            skipped = {*stages.skipped(table, task), *gates}
            await _enter(write, process, to, actor, skipped=skipped)

    @_retry_deadlock
    async def note_promotion(
        self, organization_id: str, short_id: str, promotion: Row, actor: Actor
    ) -> None:
        """Record what became of the promotion that the stage of the
        ticket asks for: queued, held and why, refused, failed, or
        shipped. A repeat of the last one for the same promotion is not
        recorded."""
        # A ticket can have one promotion for each project and commit.
        same = pg_json.Jsonb(
            {
                k: promotion.get(k)
                for k in (
                    'project_id',
                    'from_environment',
                    'environment',
                    'sha',
                )
            }
        )
        # Each round asks again: look before the ticket is locked.
        if (
            await self._last_promotion(organization_id, short_id, same)
            == promotion
        ):
            return
        async with self._write(organization_id, short_id) as write:
            last = await _fetch_one(
                write.conn,
                'SELECT payload FROM tickets.events WHERE ticket_id = %s'
                " AND type = 'stage.promotion' AND payload @> %s"
                ' ORDER BY seq DESC LIMIT 1',
                (write.task['id'], same),
            )
            if last is None or last['payload'] != promotion:
                await write.event('stage.promotion', promotion, actor)

    @_retry_deadlock
    async def fail_checks(
        self,
        organization_id: str,
        short_id: str,
        initiative_id: uuid.UUID,
        failure: Row,
        actor: Actor,
    ) -> None:
        """Act on checks that failed after Imbi promoted the work of the
        ticket. ``failure``: the payload of the ``stage.check_failed``
        event, with ``stage`` (the promote stage), ``action``,
        ``promotions`` (each with ``promotion_id``), and ``checks``. Imbi
        acts one time for each promotion, and the promotions of one
        failure count as one send-back.

        The ticket goes back to the stage that builds the work
        (:func:`stages.build`), with the checks as the note of the hand-off.
        After :data:`MAX_AGENT_NOS` of these from one stage, the owner gets
        the ticket to decide, as at a gate. With the action ``rollback``,
        Imbi queues a rollback of each promotion in the same
        transaction."""
        async with self._write(organization_id, short_id) as write:
            process = await _fetch_one(
                write.conn,
                'SELECT stages, roles, record_only FROM tickets.initiatives'
                " WHERE id = %s AND status = 'active' FOR SHARE",
                (initiative_id,),
            )
            if (
                process is None
                or process['record_only']
                or write.task['initiative_id'] != initiative_id
            ):
                return
            table = process['stages']
            at = stages.promote_at(table, failure['environment'])
            # Not when the ticket went back before the lock: _enter would
            # move it forward again over the facts that it knows.
            if not 0 <= at <= stages.place(table, write.task):
                return
            ids = [p['promotion_id'] for p in failure['promotions']]
            cursor = await write.conn.execute(
                'SELECT count(*) FILTER (WHERE EXISTS (SELECT 1 FROM'
                " jsonb_array_elements(payload->'promotions') AS p"
                " WHERE p->>'promotion_id' = ANY(%s))),"
                " count(*) FILTER (WHERE payload->>'stage' = %s"
                ' AND payload @> \'{"stopped": false}\')'
                ' FROM tickets.events WHERE ticket_id = %s'
                " AND type = 'stage.check_failed'",
                (ids, failure['stage'], write.task['id']),
            )
            done, sent = await cursor.fetchone() or (0, 0)
            if done:
                return
            # The caller read the checks before the lock: a later report
            # can pass now. Keep each promotion with a check that still
            # fails for it, and only those checks.
            cursor = await write.conn.execute(
                'WITH ticket AS (SELECT %s::uuid AS id),'  # noqa: S608
                + LATEST_CHECKS
                + ' SELECT p.id::text, l.payload FROM latest AS l'
                ' JOIN tickets.promotions AS p ON p.id = ANY(%s::uuid[])'
                ' AND p.organization_id = %s'
                " WHERE l.payload->>'verdict' = 'fail'"
                " AND l.payload->>'environment' = %s"
                " AND l.payload->>'name' = ANY(%s) AND "
                + CHECK_OF_PROMOTION
                + ' ORDER BY l.seq',
                (
                    write.task['id'],
                    ids,
                    organization_id,
                    failure['environment'],
                    [c['name'] for c in failure['checks']],
                ),
            )
            found = await cursor.fetchall()
            if not found:
                return
            kept = {promotion for promotion, _ in found}
            checks = {c['name']: c for _, c in found}
            failure = {
                **failure,
                'promotions': [
                    p
                    for p in failure['promotions']
                    if p['promotion_id'] in kept
                ],
                'checks': list(checks.values()),
            }
            ids = sorted(kept)
            if failure['action'] == 'rollback':
                # The key has the kind: one rollback for each deployment.
                await write.conn.execute(
                    'INSERT INTO tickets.promotions (organization_id,'
                    ' project_id, from_environment, to_environment, sha,'
                    ' kind) SELECT organization_id, project_id,'
                    " from_environment, to_environment, sha, 'rollback'"
                    ' FROM tickets.promotions WHERE id = ANY(%s::uuid[])'
                    " AND kind = 'promote' AND status = 'succeeded'"
                    ' ON CONFLICT DO NOTHING',
                    (ids,),
                )
            stopped = sent >= MAX_AGENT_NOS
            to = stages.build(table, at)
            await write.event(
                'stage.check_failed',
                {
                    **failure,
                    'to': None if stopped else table[to]['stage'],
                    'stopped': stopped,
                },
                actor,
            )
            note = _failed_checks_note(failure, stopped)
            if not stopped:
                await _enter(write, process, to, actor, note)
                return
            await _close_sessions(write, 'handed_off', actor)
            await _hand_off(
                write,
                HandOff('person', owners.owner_person(write.task), note=note),
                actor,
                decide=True,
            )

    async def _last_promotion(
        self, organization_id: str, short_id: str, same: pg_json.Jsonb
    ) -> Row | None:
        async with self._pool.connection() as conn:
            row = await _fetch_one(
                conn,
                'SELECT e.payload FROM tickets.events AS e'
                ' JOIN tickets.tickets AS t ON t.id = e.ticket_id'
                ' WHERE t.organization_id = %s AND t.short_id = %s'
                " AND e.type = 'stage.promotion' AND e.payload @> %s"
                ' ORDER BY e.seq DESC LIMIT 1',
                (organization_id, short_id, same),
            )
            return row['payload'] if row else None


def _failed_checks_note(failure: Row, stopped: bool) -> str:
    """The note of a hand-off after checks failed: each check with its
    value, baseline, and source."""
    found: list[str] = []
    for check in failure['checks'][:10]:
        text = str(check.get('name'))
        if check.get('value') is not None:
            text += f' = {check["value"]}'
        if check.get('baseline') is not None:
            text += f' (baseline {check["baseline"]})'
        if check.get('source'):
            text += f', {check["source"]}'
        found.append(text)
    env = failure['environment']
    note = f'Checks failed after the deploy to {env}: {"; ".join(found)}.'
    if failure['action'] == 'rollback':
        note += f' Imbi rolls back {env}.'
    if stopped:
        note += (
            f' Checks failed after {MAX_AGENT_NOS + 1} deploys from this'
            ' stage, so Imbi does not send the ticket back again. Decide'
            ' what to do.'
        )
    return note[:2000]


async def _last_observed(conn: Conn, ticket_id: uuid.UUID) -> Row | None:
    row = await _fetch_one(
        conn,
        'SELECT payload FROM tickets.events WHERE ticket_id = %s'
        " AND type = 'stage.observed' ORDER BY seq DESC LIMIT 1",
        (ticket_id,),
    )
    return row['payload'] if row else None


async def _tell_failed(write: _Write, deployment: Row, actor: Actor) -> None:
    """Tell the holder of the ticket one time that a deployment
    failed."""
    event = 'stage.deploy_failed'
    cursor = await write.conn.execute(
        'SELECT 1 FROM tickets.events WHERE ticket_id = %s AND type = %s'
        " AND payload->>'deployment_id' = %s",
        (write.task['id'], event, deployment['deployment_id']),
    )
    if await cursor.fetchone():
        return
    await write.event(event, deployment, actor)
    task = write.task
    if task['assignee_kind'] == 'person' and task['assignee']:
        holder = _assignee_of(task)
        note = f'The deployment to {deployment["environment"]} failed.'
        await write.event(
            'handed_off', {'from': holder, 'to': holder, 'note': note}, actor
        )


async def requeue_chain(
    conn: Conn, chain_id: uuid.UUID, attempt: int, actor: Actor
) -> list[_Write]:
    """Put the open tasks of a chain back in the queue (ADR 0022).

    Use this in the transaction that unpins the chain from a lost
    runner. For each task that is not closed, in task id order: close
    its open sessions (reason ``runner_lost``), write ``attempt_marker``
    with the new ``attempt``, and set the status as for a task with no
    session (see :meth:`TicketStore.close_session`): ``cancel`` closes
    it, ``pause`` makes it ``paused``, an open request makes it
    ``blocked``, else it is ``queued``. A ``running`` task increments
    ``runner_lost_count``: the runner left in the middle of the work.
    At ``RUNNER_LOST_LIMIT``, the task closes as ``failed_external``
    (``runner_lost``).

    Return the write of each task, to publish after the commit
    (:func:`after_commit`).
    """
    async with conn.cursor(row_factory=rows.dict_row) as cursor:
        await cursor.execute(
            _SELECT_TASKS
            + ' WHERE (chain_id = %s OR (chain_id IS NULL AND id = %s))'
            " AND status <> 'closed' AND assignee_kind = 'agent'"
            ' ORDER BY id FOR UPDATE',
            (chain_id, chain_id),
        )
        tasks = await cursor.fetchall()
    published: list[_Write] = []
    for task in tasks:
        write = _Write(conn, task)
        cursor = await conn.execute(
            'UPDATE tickets.sessions'
            " SET closed_at = NOW(), close_reason = 'runner_lost'"
            ' WHERE ticket_id = %s AND closed_at IS NULL'
            ' RETURNING id, stage, approves',
            (task['id'],),
        )
        closed: Row | None = None
        for session_id, stage, approves in await cursor.fetchall():
            closed = {'stage': stage, 'approves': approves}
            await write.event(
                'session.closed',
                {'session_id': str(session_id), 'reason': 'runner_lost'},
                actor,
                session_id=session_id,
            )
        await write.event(
            'attempt_marker',
            {'attempt': attempt, 'reason': 'runner_lost'},
            actor,
        )
        if task['status'] == 'running':
            await write.update(
                {'runner_lost_count': task['runner_lost_count'] + 1}
            )
        status: Status = 'queued'
        if task['status'] == 'held':
            status = 'held'
        elif task['control'] == 'pause':
            status = 'paused'
        elif await _request_open(conn, task['id']):
            status = 'blocked'
        if task['control'] == 'cancel':
            await _close(
                write,
                'cancelled_by_human',
                await _cancel_reason(conn, task['id']),
                actor,
            )
        elif task['external_write_at'] is not None:
            # A new attempt could repeat the write: a person decides.
            await _close(
                write, 'failed_external', EXTERNAL_WRITE_REPORTED, actor
            )
        elif closed and await _hand_over(write, closed, actor):
            pass
        elif write.task['runner_lost_count'] >= RUNNER_LOST_LIMIT:
            # The runner fails the same way each time: a person decides.
            await _close(write, 'failed_external', RUNNER_LOST, actor)
        elif task['status'] != status:
            await _set_status(write, status, 'runner_lost', actor)
        write.task = await _fetch_task(conn, task['id'])
        published.append(write)
    return published


async def append_event(
    conn: Conn,
    organization_id: str,
    task_id: uuid.UUID,
    event_type: str,
    payload: Row,
    actor: Actor,
) -> tuple[Row, Row] | None:
    """Write one event on a task in the transaction of ``conn``.

    For a change in another schema that the task shows, such as a
    secret resolution (ADR 0022). The task row is locked until the
    transaction ends. A closed task gets the event while its log is not
    archived. Return the task and the event, to publish after the
    commit, or ``None`` when the organization has no such task or its
    log is archived.
    """
    task = await _fetch_one(
        conn,
        _SELECT_TASKS + ' WHERE id = %s'
        ' AND organization_id = %s AND log_archived_at IS NULL FOR UPDATE',
        (task_id, organization_id),
    )
    if task is None:
        return None
    return task, await _append_event(conn, task_id, event_type, payload, actor)


async def _apply_control(
    write: _Write,
    control: Control,
    actor: Actor,
    short_id: str,
    reason: CancelReason | None = None,
) -> None:
    """Set the control value; see :meth:`TicketStore.set_control`."""
    task = write.task
    if task['assignee_kind'] == 'person':
        raise WrongAssigneeKind(short_id)
    if task['control'] == control:
        return
    if task['control'] == 'cancel':
        raise CancelPending(short_id)
    payload: Row = {'from': task['control'], 'to': control, 'actor': actor.id}
    if reason is not None:
        payload['reason'] = reason
    await write.event('control.changed', payload, actor)
    changes: Row = {'control': control}
    status = task['status']
    if not await _session_open(write.conn, task['id']):
        status = _IDLE_STATUS[control]
        if status == 'closed':
            await write.update(changes)
            await _close(
                write,
                'cancelled_by_human',
                reason or CANCELLED_WITHOUT_SESSION,
                actor,
                state_reason='control_changed',
            )
            return
        if status == 'queued' and await _request_open(write.conn, task['id']):
            status = 'blocked'
    elif control == 'run' and status == 'paused':
        status = (
            'blocked'
            if await _request_open(write.conn, task['id'])
            else 'running'
        )
    # Only a release moves a held ticket on; it reads the control.
    if task['status'] == 'held':
        status = 'held'
    if status != task['status']:
        changes['status'] = status
        await write.event(
            'state.changed',
            {
                'from': task['status'],
                'to': status,
                'reason': 'control_changed',
            },
            actor,
        )
    await write.update(changes)


async def _set_status(
    write: _Write, status: Status, reason: str, actor: Actor
) -> None:
    """Change the status of the task and write ``state.changed``."""
    await write.event(
        'state.changed',
        {'from': write.task['status'], 'to': status, 'reason': reason},
        actor,
    )
    await write.update({'status': status})


async def _sync_gate(write: _Write, actor: Actor) -> None:
    """Hold or release a ticket that has not started, by its gates.

    A ``queued`` (agent) or ``open`` (person) ticket that an open gating
    prerequisite holds becomes ``held``. A ``held`` person ticket that
    nothing holds becomes ``open``, or ``needs_review`` at a gate of its
    process. A ``held`` agent ticket becomes
    ``queued``, ``paused`` when its control is ``pause``, or ``blocked``
    when it has an open request. Other statuses do not change. The
    caller holds the row lock of the ticket.
    """
    task = write.task
    if task['status'] not in _NOT_STARTED:
        return
    cursor = await write.conn.execute(
        _GATED, (task['id'], list(DONE_OUTCOMES))
    )
    row = await cursor.fetchone()
    if row and row[0]:
        if task['status'] != 'held':
            await _set_status(write, 'held', 'gated', actor)
    elif task['status'] == 'held':
        status: Status = 'queued'
        if task['assignee_kind'] == 'person':
            status = 'needs_review' if await _at_gate(write) else 'open'
        elif task['control'] == 'pause':
            status = 'paused'
        elif await _request_open(write.conn, task['id']):
            status = 'blocked'  # It still waits for an answer.
        await _set_status(write, status, 'released', actor)
        process = await _process(write)
        if process is None:
            return
        table = process['stages']
        at = stages.index(table, stages.current(task))
        if at >= 0 and (
            stages.passes(table[at])
            or stages.seen(table, at, task['facts'] or ())
        ):
            await _enter(write, process, at, actor)


def _done(task: Row) -> bool:
    """Whether ``task`` closed with an outcome that releases the tickets
    that it gates."""
    return task['status'] == 'closed' and task['outcome'] in DONE_OUTCOMES


async def _release_dependents(
    conn: Conn, dependent_ids: list[uuid.UUID], actor: Actor
) -> list[_Write]:
    """Release each ``held`` ticket of ``dependent_ids`` that no gate
    holds; see :func:`_sync_gate`.

    The caller holds the lock of the prerequisite. The dependents lock
    after it, in task id order. Every change to a dependency locks the
    prerequisite first, so it waits for this transaction or this one
    waits for it. Return the write of each released ticket, to publish
    after the commit.
    """
    if not dependent_ids:
        return []
    async with conn.cursor(row_factory=rows.dict_row) as cursor:
        await cursor.execute(
            _SELECT_TASKS + " WHERE t.status = 'held' AND t.id = ANY(%s)"
            ' ORDER BY t.id FOR UPDATE',
            (dependent_ids,),
        )
        dependents = await cursor.fetchall()
    released: list[_Write] = []
    for dependent in dependents:
        if released:
            # The end of an earlier one can have released it.
            dependent = await _fetch_task(conn, dependent['id'])
            if dependent['status'] != 'held':
                continue
        # A person's close of the prerequisite is not their own change
        # of the dependent: its release counts in the lineage cap.
        write = _Write(conn, dependent, own=False)
        await _sync_gate(write, actor)
        if write.events:
            # The release can end it, which releases more tickets.
            released += [write, *write.released]
    return released


def _returns(task: Row, outcome: Outcome, actor: Actor) -> bool:
    """Whether a close of ``task`` returns it to its owner instead: it
    has a ``return_step``, is with a person who is not the owner, the
    outcome is done, and the owner does not close it."""
    owner = (task['owner'] or '').lower()
    return bool(
        task['return_step']
        and owners.is_person(owner)
        and outcome in DONE_OUTCOMES
        and task['assignee_kind'] == 'person'
        and (task['assignee'] or '').lower() != owner
        and (actor.id or '').lower() != owner
    )


async def _return_to_owner(
    write: _Write, reason: str | None, actor: Actor
) -> None:
    """Give a person ticket back to its owner as ``open`` for its
    ``return_step``, with ``assignee.changed`` (reason ``returned``,
    ``reason`` as the note), so the owner gets a handoff message. The
    step stays until the owner closes the ticket. A ``held`` ticket
    stays ``held``: its gate is still open. Each open request is
    withdrawn, so the owner sees the ``return_step``."""
    task = write.task
    status: Status = 'held' if task['status'] == 'held' else 'open'
    await _withdraw_requests(write, actor)
    await write.event(
        'assignee.changed',
        {
            'from': task['assignee'],
            'to': task['owner'],
            'note': reason,
            'reason': 'returned',
        },
        actor,
    )
    if task['status'] != status:
        await write.event(
            'state.changed',
            {'from': task['status'], 'to': status, 'reason': 'returned'},
            actor,
        )
    await write.update(
        {'assignee': task['owner'], 'status': status, 'progress_note': None}
    )


async def _close(
    write: _Write,
    outcome: Outcome,
    reason: str | None,
    actor: Actor,
    *,
    state_reason: str = 'outcome_set',
    output: Row | None = None,
) -> None:
    """End the work of the holder with an outcome.

    In a process, the ticket goes to its next stage (see
    :func:`_leave`), with ``output``, the structured output of the agent.

    An agent ticket that a person made does not close: it goes to its
    owner as ``needs_review``, with the outcome in ``state.changed``
    (:func:`_needs_review`). Each other ticket closes (:func:`_end`).

    Raises:
        stages.GateOpen: A person closes a ticket as done that waits for
            an approver.

    """
    process = None if outcome in _NO_REVIEW_OUTCOMES else await _process(write)
    if process is not None:
        if write.task['control'] == 'cancel':
            # The cancel waits for the end of the session.
            outcome = 'cancelled_by_human'
        elif await _leave(write, process, outcome, reason, actor, output):
            return
    elif _needs_review(write.task, outcome):
        await _to_review(write, outcome, reason, actor)
        return
    elif _returns(write.task, outcome, actor):
        await _return_to_owner(write, reason, actor)
        return
    await _end(write, outcome, reason, actor, state_reason)


async def _to_review(
    write: _Write, outcome: Outcome, reason: str | None, actor: Actor
) -> None:
    """Give the ticket of an agent to its owner as ``needs_review``. It
    goes to nobody when the service account of an agent owns it;
    ``handoffs`` tells the team."""
    await _close_sessions(write, 'handed_off', actor)
    await _hand_off(
        write,
        HandOff('person', owners.owner_person(write.task), note=reason),
        actor,
        review=outcome,
    )


async def _end(
    write: _Write,
    outcome: Outcome,
    reason: str | None,
    actor: Actor,
    state_reason: str = 'outcome_set',
) -> None:
    """Close the task.

    Close each open session (``session.closed``), withdraw each open
    request (``request.withdrawn``), then write ``state.changed`` (with
    ``state_reason``) and ``outcome.set``. A ``done_*`` outcome
    releases the dependents that the task gates, in this transaction.
    """
    await _close_sessions(write, 'task_closed', actor)
    await _withdraw_requests(write, actor)
    await write.event(
        'state.changed',
        {
            'from': write.task['status'],
            'to': 'closed',
            'reason': state_reason,
        },
        actor,
    )
    await write.event(
        'outcome.set', {'outcome': outcome, 'reason': reason}, actor
    )
    await write.update(
        {
            'status': 'closed',
            'outcome': outcome,
            'outcome_reason': reason,
            'closed_at': datetime.datetime.now(datetime.UTC),
            'return_step': None,
            'progress_note': None,
        }
    )
    if outcome in DONE_OUTCOMES:
        cursor = await write.conn.execute(
            'SELECT dependent_ticket_id FROM tickets.ticket_dependencies'
            ' WHERE prerequisite_ticket_id = %s AND gates',
            (write.task['id'],),
        )
        write.released = await _release_dependents(
            write.conn, [row[0] for row in await cursor.fetchall()], actor
        )


async def _chain_state(conn: Conn, task: Row) -> str | None:
    """Lock the chain row of ``task`` and return its state; ``None``
    when no runner claimed the chain yet."""
    cursor = await conn.execute(
        'SELECT state FROM harness.chains WHERE root_ticket_id = %s'
        ' FOR UPDATE',
        (task['chain_id'] or task['id'],),
    )
    row = await cursor.fetchone()
    return None if row is None else str(row[0])


def _assignee_of(row: Row) -> Row:
    """One side of a ``handed_off`` event."""
    if row['assignee_kind'] == 'person':
        return {'kind': 'person', 'assignee': row['assignee']}
    return {
        'kind': 'agent',
        'agent_id': row['agent_id'],
        'agent_version': row['agent_version'],
    }


async def _assignee_columns(conn: Conn, task: Row, to: HandOff) -> Row:
    """The assignee columns of ``task`` for the assignee ``to``.

    The task budget of an agent caps the budget of the ticket, as for a
    create. A person ticket keeps its budget, which the agent periods
    count against. An agent works under the platform configuration that
    the organization has now, as a new ticket does, not the one of the
    create.
    """
    columns: Row = {
        'assignee_kind': to.assignee_kind,
        'assignee': to.assignee,
        'agent_id': to.agent_id,
        'agent_version': to.agent_version,
        'prompt_version': to.prompt_version,
        'service_account_id': to.service_account_id,
    }
    if to.assignee_kind == 'agent':
        budgets = [b for b in (task['budget'], to.budget) if b is not None]
        columns['budget'] = min(budgets, default=None)
        cursor = await conn.execute(
            'SELECT max(version) FROM harness.platform_configs'
            ' WHERE organization_id = %s',
            (task['organization_id'],),
        )
        row = await cursor.fetchone()
        columns['platform_config_version'] = row[0] if row else None
    return columns


def _tells_holder(to: HandOff) -> bool:
    """Whether a hand-off to the person who holds the ticket writes
    ``handed_off``: it has a note and a message. Without them it
    writes nothing, so a repeat does not spam the person."""
    return (
        to.assignee_kind == 'person'
        and to.assignee is not None
        and to.notify
        and bool((to.note or '').strip())
    )


def _quiet(to: HandOff) -> Row:
    """``{'notify': False}`` for a handoff with no message, else
    nothing, so the payload of a usual handoff does not change."""
    return {} if to.notify else {'notify': False}


async def _queue_done_chain(conn: Conn, chain_id: uuid.UUID) -> None:
    """Put a ``done`` chain back in the queue with a new attempt, so
    that a runner claims its ticket again."""
    await conn.execute(
        "UPDATE harness.chains SET state = 'queued',"
        ' attempt = attempt + 1, runner_id = NULL, updated_at = NOW()'
        " WHERE root_ticket_id = %s AND state = 'done'",
        (chain_id,),
    )


async def _withdraw_requests(write: _Write, actor: Actor) -> None:
    """Withdraw each open request of the task (``request.withdrawn``)."""
    cursor = await write.conn.execute(
        "UPDATE tickets.requests SET status = 'withdrawn',"
        ' resolved_at = NOW(), resolved_by = %s'
        " WHERE ticket_id = %s AND status = 'open'"
        ' RETURNING id',
        (actor.id, write.task['id']),
    )
    for (request_id,) in sorted(await cursor.fetchall()):
        await write.event(
            'request.withdrawn', {'request_id': str(request_id)}, actor
        )


def workflow_step_origin(
    task: dict[str, typing.Any],
) -> tuple[str, str] | None:
    """Return the run id and node key of the workflow step that made
    ``task``, or ``None``.

    Only the agent step route of imbi-api writes ``workflow_run_id`` in
    an origin record (``workflow_runs._agent_step``).
    """
    origin: dict[str, typing.Any] = task['origin'] or {}
    run_id = origin.get('workflow_run_id')
    if not run_id:
        return None
    return str(run_id), str(origin.get('node_key') or '')


#: The keys of the origin record of a ticket that a ``create_ticket``
#: step made: the run, the node key of the step, and the workflow id.
#: Not ``workflow_run_id``: the ticket is not the work of the step, so
#: the run does not cancel it when it ends.
CREATED_BY_RUN = 'created_by_run'
CREATED_BY_NODE = 'created_by_node'
CREATED_BY_WORKFLOW = 'created_by_workflow'


def _origin_run_id(task: Row, *keys: str) -> uuid.UUID | None:
    """Return the run id in the first of ``keys`` that the origin record
    of ``task`` has, or ``None``."""
    origin: Row = task.get('origin') or {}
    value = next((origin[k] for k in keys if origin.get(k)), None)
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def created_by_workflow(task: dict[str, typing.Any]) -> str | None:
    """Return the id of the workflow whose ``create_ticket`` step made
    ``task``, or ``None``.

    Only the ``create_ticket`` route of imbi-api writes
    :data:`CREATED_BY_WORKFLOW` in an origin record.
    """
    origin: dict[str, typing.Any] = task['origin'] or {}
    workflow_id = origin.get(CREATED_BY_WORKFLOW)
    return str(workflow_id) if workflow_id else None


#: The outcomes that close an agent ticket that a person made: a
#: person, an operator, or another ticket ended it. Every other outcome,
#: done or failed, goes to the owner for review.
_NO_REVIEW_OUTCOMES: frozenset[Outcome] = frozenset(
    {
        'cancelled_by_human',
        'interrupted_by_operator',
        'superseded',
        'suppressed_duplicate',
    }
)


def _needs_review(task: Row, outcome: Outcome) -> bool:
    """Return whether an agent ticket that a person made, or that a
    ``create_ticket`` step made for its owner, goes back to its owner
    for review when it ends with ``outcome``. The step ticket of a
    workflow run that a person started has a ``human`` origin too; it
    closes, so that the run goes on. A ticket that a person cancels
    closes too. A ``held`` ticket closes, so that its outcome stays on
    it."""
    return (
        task['status'] != 'held'
        and task['assignee_kind'] == 'agent'
        and (
            task['origin_kind'] == 'human'
            or created_by_workflow(task) is not None
        )
        and workflow_step_origin(task) is None
        and task['control'] != 'cancel'
        and outcome not in _NO_REVIEW_OUTCOMES
    )


async def _hand_off(
    write: _Write,
    to: HandOff,
    actor: Actor,
    *,
    review: Outcome | None = None,
    decide: bool = False,
) -> None:
    """Change the assignee kind; see :meth:`TicketStore.hand_off`.

    With ``review``, the outcome of the agent, or with ``decide``, the
    ticket goes to the person as ``needs_review`` instead of ``open``.
    """
    task = write.task
    await _withdraw_requests(write, actor)
    status: Status
    if task['status'] == 'held':
        status = 'held'
    elif to.assignee_kind == 'agent':
        status = 'queued'
    elif review is not None or decide:
        status = 'needs_review'
    else:
        status = 'open'

    await write.event(
        'handed_off',
        {
            'from': _assignee_of(task),
            'to': _assignee_of(dataclasses.asdict(to)),
            'note': to.note,
            **_quiet(to),
        },
        actor,
    )
    if status != task['status']:
        change: Row = {'from': task['status'], 'to': status}
        change['reason'] = (
            'review_requested' if status == 'needs_review' else 'handed_off'
        )
        if review is not None:
            change['outcome'] = review
        await write.event('state.changed', change, actor)
    # One write, so the checks of the assignee kind hold on the row.
    changes: Row = {
        'status': status,
        'control': 'run',
        'period_started_at': datetime.datetime.now(datetime.UTC),
        'runner_lost_count': 0,
        'return_step': to.return_step,
        'progress_note': None,
        **await _assignee_columns(write.conn, task, to),
    }
    if to.assignee_kind == 'agent':
        await _queue_done_chain(write.conn, task['chain_id'] or task['id'])
    if review is not None:
        write.review = (review, to.note)
    await write.update(changes)


# --- The process of an initiative (ADR 0039) ---------------------------


def follows_process(origin_kind: str, origin: Row | None) -> bool:
    """Whether a ticket with this origin follows the process of its
    initiative. The internal work of another ticket, of a workflow step,
    or of a swarm run does not: it ends where it started."""
    return (
        origin_kind
        not in (
            *CHILD_ORIGIN_KINDS,
            SWARM_RUN_ORIGIN,
            PM_ANALYSIS_ORIGIN,
            PROMOTION_REVIEW_ORIGIN,
        )
        and workflow_step_origin({'origin': origin}) is None
    )


def in_process(task: Row) -> bool:
    """Whether the ticket follows a process, as it was read."""
    return bool(_initiative(task).get('process')) and follows_process(
        task['origin_kind'], task['origin']
    )


async def _process_of(
    conn: Conn, initiative_id: uuid.UUID | None
) -> Row | None:
    """The ``stages`` and the ``roles`` of the process of an initiative.
    They stay until the commit, also when there are no stages: an edit
    that adds them waits, and then sees what this transaction did."""
    if initiative_id is None:
        return None
    row = await _fetch_one(
        conn,
        'SELECT stages, roles,'  # noqa: S608
        + _IN_FORCE
        + ' AS in_force FROM tickets.initiatives WHERE id = %s FOR SHARE',
        (initiative_id,),
    )
    return row if row and row['in_force'] else None


async def _process_for_new(
    conn: Conn, task: NewTask, initiative_id: uuid.UUID | None
) -> Row | None:
    """The process that a new ticket follows.

    Raises:
        stages.StageRefused: The PM agent chose a stage, and the
            initiative has no process now.

    """
    if not follows_process(task.origin_kind, task.origin):
        return None
    process = await _process_of(conn, initiative_id)
    if (
        process is None
        and task.origin_kind == PM_ORIGIN
        and stages.FIELD in task.custom_fields
    ):
        raise stages.StageRefused('the initiative has no process now')
    return process


async def _process(write: _Write) -> Row | None:
    """The process that the ticket follows."""
    task = write.task
    if not follows_process(task['origin_kind'], task['origin']):
        return None
    return await _process_of(write.conn, task['initiative_id'])


async def _at_gate(write: _Write) -> tuple[Row, int] | None:
    """The process of a ticket that waits at a gate, and the place of
    the gate."""
    process = await _process(write)
    if process is None:
        return None
    at = stages.gate_at(process['stages'], stages.current(write.task))
    return None if at is None else (process, at)


def _gate_of(process: Row, stage: str | None) -> Row | None:
    """The approver of the gate ``stage`` and the person in its role, to
    see if a change of the process changed who decides."""
    at = stages.gate_at(process['stages'], stage)
    if at is None:
        return None
    approver = process['stages'][at]['approver']
    return {**approver, 'person': process['roles'].get(approver['role'])}


def _approves(task: Row, process: Row, at: int, email: str | None) -> bool:
    """Whether the person holds the role that approves the gate. Only
    the initiative says who: a role of the ticket with the same name does
    not count, because more people can change a ticket. The owner decides
    for an approver agent that has no role, but only after that agent
    passed the decision on."""
    role = process['stages'][at]['approver']['role']
    if role:
        held = process['roles'].get(role)
    else:
        held = task['owner'] if task['assignee_kind'] == 'person' else None
    return bool(held and email) and str(held).lower() == str(email).lower()


async def _may_answer(
    conn: Conn, task: Row, request: Row, actor: Actor
) -> bool:
    """Whether ``actor`` can answer the request. A person can: the
    route checks ``ticket:resolve``. An agent can only answer a request
    that goes to it, and never one of a ticket that it worked, so it
    cannot answer its own request (PRD H11). The PM agent answers only
    a question that goes to it (PRD H3). Imbi approves only an approval
    with no approver (PRD H10)."""
    kind = request['answerer_kind']
    if actor.kind == 'human':
        return True
    if actor.kind == 'agent':
        if not (
            actor.id and kind == 'agent' and request['answerer'] == actor.id
        ):
            return False
        # Again at the answer: the agent can have worked the ticket
        # since the route. The lock holds off a new session until the
        # answer commits.
        await _lock_agent(conn, actor.id)
        return actor.id != task['agent_id'] and not await _worked(
            conn, task, actor.id
        )
    if actor == IMBI:
        return kind is None and request['kind'] == 'approval'
    return actor.kind == 'system' and (
        kind == 'pm' and request['kind'] == 'feedback'
    )


async def _agent_nos(conn: Conn, task: Row, stage: str) -> int:
    """How many times an agent said no at the gate ``stage``."""
    cursor = await conn.execute(
        'SELECT count(*) FROM tickets.events WHERE ticket_id = %s'
        " AND type = 'stage.decided' AND actor_kind = 'agent'"
        " AND payload->>'stage' = %s AND payload->>'decision' = 'no'",
        (task['id'], stage),
    )
    row = await cursor.fetchone()
    return int(row[0]) if row else 0


async def _pm_returns(
    conn: Conn, task: Row, table: list[Row], actor: Actor
) -> int:
    """How many times ``actor``, the PM agent, sent the ticket back since
    a person last did something on it."""
    cursor = await conn.execute(
        "SELECT payload->'from'->>%(field)s, payload->'to'->>%(field)s"
        ' FROM tickets.events WHERE ticket_id = %(ticket)s'
        " AND type = 'custom_fields.changed' AND actor_kind = %(kind)s"
        ' AND actor_id = %(actor)s AND seq > coalesce((SELECT max(seq)'
        ' FROM tickets.events WHERE ticket_id = %(ticket)s'
        " AND actor_kind = 'human'), 0)",
        {
            'field': stages.FIELD,
            'ticket': task['id'],
            'kind': actor.kind,
            'actor': actor.id,
        },
    )
    return sum(
        0 <= stages.index(table, to) < stages.index(table, before)
        for before, to in await cursor.fetchall()
    )


async def _worked(conn: Conn, task: Row, agent_id: str) -> bool:
    """Whether the agent did work of the ticket or of its descendants. A
    session that approves a stage is not work."""
    cursor = await conn.execute(
        _DOWN  # noqa: S608
        + ' SELECT EXISTS (SELECT 1 FROM tickets.sessions AS s'
        ' JOIN down ON down.id = s.ticket_id'
        ' WHERE s.agent_id = %s AND NOT s.approves)',
        ([task['id']], agent_id),
    )
    row = await cursor.fetchone()
    return bool(row and row[0])


async def _agent(task: Row, agent_id: str) -> HandOff | None:
    """The agent as an assignee. The lookup reads the graph, so it must
    not run while the ticket is locked; see :func:`_retry_deadlock`."""
    key = (task['organization_id'], agent_id)
    found = _agents.get()
    if found is None:
        return typing.cast('HandOff | None', await _resolve_agent(*key))
    if key not in found:
        raise _AgentUnknown(*key)
    return typing.cast('HandOff | None', found[key])


async def _owner_team(conn: Conn, task: Row) -> str | None:
    """The team that owns all the projects of the ticket. As
    :func:`_agent`, it reads the graph with no lock held."""
    async with conn.cursor(row_factory=rows.dict_row) as cursor:
        await cursor.execute(
            'SELECT project_id FROM tickets.ticket_projects'
            ' WHERE organization_id = %s AND ticket_id = %s'
            ' ORDER BY project_id',
            (task['organization_id'], task['id']),
        )
        ids = [str(row['project_id']) for row in await cursor.fetchall()]
    if not ids:
        return None
    key = (task['organization_id'], _OWNER_OF + ','.join(ids))
    found = _agents.get()
    if found is None:
        return typing.cast('str | None', await _resolve_agent(*key))
    if key not in found:
        raise _AgentUnknown(*key)
    return typing.cast('str | None', found[key])


async def _approver(
    write: _Write, process: Row, at: int, *, person: bool
) -> HandOff:
    """Who decides the gate. ``person``: its agent passed the decision
    on. An agent cannot approve its own work. The owner gets the ticket
    when there is no role to pass it to. Nobody gets it when nobody holds
    the role: the gate waits."""
    gate = process['stages'][at]['approver']
    if person:
        gate = {**gate, 'agent': None}
    return await approver(
        write.conn, write.task, gate, process['roles']
    ) or HandOff('person', owners.owner_person(write.task))


def role_person(approval: Row, roles: Row) -> str | None:
    """The person in the approver role of ``approval``, if any."""
    role = approval.get('role')
    return roles.get(role) if role else None


async def approver(
    conn: Conn, task: Row, approval: Row, roles: Row
) -> HandOff | None:
    """Who approves for ``approval``: its agent, when that agent did not
    work the ticket (PRD H11) and can take work, else the person in its
    role (``None`` when nobody has the role). ``None``: no approver."""
    agent = approval.get('agent')
    if (
        agent
        and not await _worked(conn, task, agent)
        and (to := await _agent(task, agent))
    ):
        return to
    if approval.get('role'):
        return HandOff('person', role_person(approval, roles))
    return None


async def _holder_of(
    write: _Write, process: Row, at: int, actor: Actor
) -> HandOff:
    """Who holds a stage that is not a gate: its agent, the queue of its
    team, or the first of its roles that a person has. Else the owner."""
    task, holder = write.task, process['stages'][at]['holder']
    if holder['agent'] and (to := await _agent(task, holder['agent'])):
        return to
    team = holder['team']
    if holder.get('owner_team'):
        # Not one owning team: the roles, else the owner of the ticket.
        team = await _owner_team(write.conn, task)
    if team:
        if task['team_id'] != team:
            await write.event(
                'team.changed',
                {'from': task['team_id'], 'to': team},
                actor,
            )
            await write.update({'team_id': team})
        return HandOff('person')
    roles: Row = {**process['roles'], **(task['roles'] or {})}
    return HandOff(
        'person',
        next((roles[r] for r in holder['roles'] if roles.get(r)), None)
        or owners.owner_person(task),
    )


async def _set_stage(write: _Write, stage: str | None, actor: Actor) -> None:
    """Set the stage, with the event and the outbox row that
    :meth:`TicketStore.set_fields_changed` writes for a custom field."""
    old: Row = write.task['custom_fields'] or {}
    if old.get(stages.FIELD) == stage:
        return
    new: Row = stages.split(old)[0]
    if stage is not None:
        new[stages.FIELD] = stage
    await write.event('custom_fields.changed', {'from': old, 'to': new}, actor)
    await write.update({'custom_fields': _jsonb(new)})
    write.outbox |= await _write_fields_outbox(
        write.conn, write.task, write.by_person, old, new
    )


async def _set_deciding(write: _Write, decides: bool) -> None:
    """Make the agent of the ticket return a decision, or again the output
    that the ticket asks for."""
    task = write.task
    if task['deciding'] == decides:
        return
    schema, kept = (
        (stages.DECISION_SCHEMA, task['output_schema'])
        if decides
        else (task['work_schema'], None)
    )
    await write.update(
        {
            'deciding': decides,
            'output_schema': _jsonb(schema),
            'work_schema': _jsonb(kept),
        }
    )


async def _enter(
    write: _Write,
    process: Row,
    to: int,
    actor: Actor,
    note: str | None = None,
    *,
    person: bool = False,
    skipped: set[int] | None = None,
) -> None:
    """Put the ticket in the stage ``to`` and hand it to who holds it. A
    decision with no approver passes at once, and so does a fact that is
    already true, unless the ticket goes ``back``. After the last stage,
    the ticket closes as done, or goes to the first gate that a fact
    skipped (``skipped``, by default those of the ticket). ``person``: see
    :func:`_approver`.

    While an agent works the ticket, only the stage changes: the end of
    its session moves the ticket on."""
    table, task = process['stages'], write.task
    at = stages.index(table, stages.current(task))
    back = to < stages.place(table, task)
    while to < len(table) and (
        stages.passes(table[to])
        or (not back and stages.seen(table, to, task['facts'] or ()))
    ):
        to += 1
    # A ticket that goes back reaches the later gates again.
    left = sorted(
        i
        for i in (stages.skipped(table, task) if skipped is None else skipped)
        if i < to or i == to == at
    )
    if to == len(table) and left:
        to = left[0]
    names = [table[i]['stage'] for i in left]
    if names != (task['skipped_gates'] or []):
        await write.update({'skipped_gates': _jsonb(names)})
    await _set_stage(write, table[min(to, len(table) - 1)]['stage'], actor)
    if write.task['control'] == 'cancel':
        return  # The end of the session closes it.
    working = await _session_open(write.conn, task['id'])
    if to == len(table):
        # A held ticket ends when it is released; see _sync_gate.
        if write.task['status'] != 'held' and not working:
            await _end(write, 'done_acted', note, actor)
        return
    if working:
        return
    gate = stages.is_gate(table[to])
    holder = (
        await _approver(write, process, to, person=person)
        if gate
        else await _holder_of(write, process, to, actor)
    )
    # The owner has nothing to do while the ticket waits for a fact.
    waits = table[to]['exit'] == 'fact' and not any(
        table[to]['holder'].values()
    )
    await _give(
        write,
        dataclasses.replace(holder, note=note, notify=not waits or bool(note)),
        actor,
        gate,
    )


async def _give(
    write: _Write, to: HandOff, actor: Actor, decide: bool
) -> None:
    """Hand the ticket to the holder of a stage. ``decide``: it is a gate,
    so an agent must return a decision."""
    await _set_deciding(write, decide and to.assignee_kind == 'agent')
    await _hand_off(write, to, actor, decide=decide)
    if to.assignee_kind == 'agent':
        # Each stage has the budget of its agent, and the cost of the
        # ticket is for all the stages.
        await write.update(
            {
                'budget': None
                if to.budget is None
                else write.task['cost_total'] + to.budget
            }
        )


async def _to_approver(
    write: _Write, process: Row, at: int, to: HandOff, actor: Actor
) -> None:
    """Hand a ticket at a gate to its approver, and to nobody else."""
    if to.assignee_kind == 'person':
        task = write.task
        if actor.kind == 'agent':
            # It passes the decision on.
            task = {**task, 'assignee_kind': 'person'}
        allowed = _approves(task, process, at, to.assignee)
    else:
        allowed = to.agent_id == process['stages'][at]['approver'][
            'agent'
        ] and not await _worked(write.conn, write.task, str(to.agent_id))
    if not allowed:
        raise stages.GateOpen('only the approver of the stage can have it')
    await _give(write, to, actor, True)


async def _start(
    write: _Write, process: Row, stage: typing.Any, actor: Actor
) -> None:
    """Put a new ticket in ``stage``, or in the first one."""
    if stage is None:
        await _enter(write, process, 0, actor)
    else:
        # The PM agent can start a ticket past the first stage, with the
        # limits of its moves.
        pm = write.task['origin_kind'] == PM_ORIGIN
        await _request_move(write, process, stage, None, actor, pm=pm)


def _place(process: Row, stage: typing.Any) -> int:
    at = stages.index(process['stages'], stage)
    if at < 0:
        raise stages.StageUnknown(f'the process has no stage {stage!r}')
    return at


async def _check_idle(write: _Write) -> None:
    """Raise when an agent works the ticket, or a cancel waits for it."""
    if write.task['control'] == 'cancel':
        raise CancelPending(write.task['short_id'])
    if await _session_open(write.conn, write.task['id']):
        raise SessionOpen(write.task['short_id'])
    # A runner has the ticket, but did not open its session yet. After an
    # agent gave the ticket to a person, its chain can still run.
    if (
        write.task['assignee_kind'] == 'agent'
        and await _chain_state(write.conn, write.task) in PINNED_CHAIN_STATES
    ):
        raise ChainPinned(write.task['short_id'])


async def _request_move(
    write: _Write,
    process: Row,
    stage: typing.Any,
    note: str | None,
    actor: Actor,
    *,
    pm: bool = False,
) -> bool:
    """Move the ticket to ``stage`` for a caller, if the process permits
    it. Return whether it moved."""
    table, task = process['stages'], write.task
    to = _place(process, stage)
    at = stages.index(table, stages.current(task))
    if at == to:
        return False
    if pm:
        stages.check_pm_move(table, at, to, task['facts'] or ())
        if (
            to < at
            and await _pm_returns(write.conn, task, table, actor)
            >= MAX_PM_RETURNS
        ):
            raise stages.StageRefused(
                f'the PM agent sent the ticket back {MAX_PM_RETURNS} times'
                ' and no person acted on it: a person decides'
            )
    else:
        stages.check_move(table, at, to, person=actor.kind == 'human')
    await _check_idle(write)
    await _enter(write, process, to, actor, note)
    return True


async def _commits(conn: Conn, task: Row) -> dict[str, str]:
    """The newest commit of each pull request of the ticket, which an
    approval covers. Empty after an error: the approval then covers no
    commit, and Imbi refuses to deploy them."""
    row = await _fetch_one(
        conn,
        'SELECT' + _PR_URLS + ' FROM tickets.tickets AS t WHERE t.id = %s',
        (task['id'],),
    )
    urls: list[str] = row['pr_urls'] if row else []
    if not urls or _commit_reader is None:
        return {}
    try:
        # It keeps the ticket locked, so it must be short.
        async with asyncio.timeout(5):
            return await _commit_reader(urls)
    except Exception:
        LOGGER.exception('No commits for the approval of %s', task['short_id'])
        return {}


async def _decide(
    write: _Write,
    process: Row,
    at: int,
    decision: stages.Decision,
    note: str | None,
    actor: Actor,
    *,
    override: bool = False,
) -> None:
    """Record the decision of a gate, and move the ticket: on after a yes,
    and after a no to the stage that the gate names, or to its end."""
    stage = process['stages'][at]
    await write.event(
        'stage.decided',
        {
            'stage': stage['stage'],
            'decision': decision,
            'note': note,
            'override': override,
            'commits': (
                await _commits(write.conn, write.task)
                if decision == 'yes'
                else {}
            ),
        },
        actor,
    )
    await _set_deciding(write, False)
    skipped = stages.skipped(process['stages'], write.task)
    if decision == 'yes' and at in skipped:
        # The work after it is already done, while its facts still hold.
        table = process['stages']
        known = write.task['facts'] or ()
        end = next(
            (
                i
                for i in range(at + 1, len(table))
                if stages.fact_key(table[i])
                and not stages.seen(table, i, known)
            ),
            len(table),
        )
        await _enter(write, process, end, actor, note, skipped=skipped - {at})
    elif decision == 'yes':
        await _enter(write, process, at + 1, actor, note)
    elif stage['on_no']:
        to = _place(process, stage['on_no'])
        await _enter(write, process, to, actor, note)
    else:
        await _end(
            write,
            'cancelled_by_human'
            if actor.kind == 'human'
            else 'no_reason_to_run',
            note or 'declined',
            actor,
        )


async def _leave(
    write: _Write,
    process: Row,
    outcome: Outcome,
    reason: str | None,
    actor: Actor,
    output: Row | None,
) -> bool:
    """Move the ticket on when its holder ends the work. Return ``False``
    when the ticket closes: it was the last stage.

    An agent that failed stops the ticket: its owner gets it. When the
    process changed the stage while the agent worked, that work does not
    finish the new stage: the ticket goes to who holds it.

    Raises:
        stages.GateOpen: A person closes a ticket that waits for an
            approver.
        stages.StageRefused: A person closes a ticket that waits for a
            fact.

    """
    table, task = process['stages'], write.task
    at = stages.index(table, stages.current(task))
    agent = task['agent_id']
    if outcome in DONE_OUTCOMES and await _stage_changed(write, table):
        await _close_sessions(write, 'handed_off', actor)
        await _enter(write, process, max(at, 0), actor, reason)
        return True
    if stages.gate_at(table, stages.current(task)) is not None:
        if agent is None:
            raise stages.GateOpen(
                f'stage {table[at]["stage"]!r} waits for its approver'
            )
        await _close_sessions(write, 'handed_off', actor)
        decides = str(agent) == table[at]['approver']['agent']
        decision = (output or {}).get('decision')
        note = (output or {}).get('reason') or reason
        if (
            decides
            and outcome in DONE_OUTCOMES
            and decision in ('yes', 'no')
            and not await _worked(write.conn, task, str(agent))
            and not (
                decision == 'no'
                and await _agent_nos(write.conn, task, table[at]['stage'])
                >= MAX_AGENT_NOS
            )
        ):
            await _decide(write, process, at, decision, note, actor)
        else:
            # It asks for a person, or it failed. An agent that worked
            # when the ticket got here is not the approver.
            await _enter(write, process, at, actor, note, person=decides)
        return True
    if outcome not in DONE_OUTCOMES:
        if agent is None:
            return False
        await _to_review(write, outcome, reason, actor)
        return True
    if at >= 0 and (fact := stages.fact_key(table[at])):
        if agent is not None:
            # The next round of the facts moves it, when the fact is true.
            await _close_sessions(write, 'handed_off', actor)
            known = {*(task['facts'] or ())} - {fact}
            await write.update({'facts': _jsonb(sorted(known))})
            owner = owners.owner_person(task)
            to = HandOff('person', owner, note=reason, notify=False)
            await _give(write, to, actor, False)
            return True
        if fact not in (task['facts'] or ()):
            raise stages.StageRefused(
                f'stage {table[at]["stage"]!r} waits for {fact}'
            )
    if at == len(table) - 1 and not stages.skipped(table, task):
        return False
    await _close_sessions(write, 'handed_off', actor)
    await _enter(write, process, at + 1, actor, reason)
    return True


async def _stage_changed(write: _Write, table: list[Row]) -> bool:
    """Whether the ticket has an open session, and each one opened for
    different work; see :func:`_for_stage`."""
    cursor = await write.conn.execute(
        'SELECT stage, approves FROM tickets.sessions'
        ' WHERE ticket_id = %s AND closed_at IS NULL',
        (write.task['id'],),
    )
    opened = await cursor.fetchall()
    return bool(opened) and not any(
        _for_stage(write.task, table, *session) for session in opened
    )


def _for_stage(
    task: Row, table: list[Row], stage: str | None, approves: bool
) -> bool:
    """Whether a session that opened in ``stage`` is for the stage that
    the ticket has now. An edit of the process can also make a gate of a
    stage of work, or the reverse, with the same name."""
    now = stages.current(task)
    gate = stages.gate_at(table, now) is not None
    return stage == now and approves == gate


async def _hand_over(write: _Write, session: Row, actor: Actor) -> bool:
    """After the last session of a ticket closed with no outcome, hand it
    to who holds its stage when the process changed that stage while the
    agent worked. Return ``False`` when it did not. A pause stays."""
    process = await _process(write)
    if process is None or _for_stage(
        write.task, process['stages'], session['stage'], session['approves']
    ):
        return False
    paused = write.task['control'] == 'pause'
    at = stages.index(process['stages'], stages.current(write.task))
    await _enter(write, process, max(at, 0), actor)
    if paused and write.task['status'] == 'queued':
        await write.update({'control': 'pause'})
        await _set_status(write, 'paused', 'session_closed', actor)
    return True


async def _close_sessions(write: _Write, reason: str, actor: Actor) -> None:
    """Close every open session of the task, each with ``session.closed``."""
    cursor = await write.conn.execute(
        'UPDATE tickets.sessions SET closed_at = NOW(), close_reason = %s'
        ' WHERE ticket_id = %s AND closed_at IS NULL RETURNING id',
        (reason, write.task['id']),
    )
    for (session_id,) in await cursor.fetchall():
        await write.event(
            'session.closed',
            {'session_id': str(session_id), 'reason': reason},
            actor,
            session_id=session_id,
        )


async def _session(
    conn: Conn, task_id: uuid.UUID, session_id: uuid.UUID
) -> Row:
    session = await _fetch_one(
        conn,
        'SELECT * FROM tickets.sessions WHERE id = %s AND ticket_id = %s',
        (session_id, task_id),
    )
    if session is None:
        raise SessionNotFound(str(session_id))
    return session


async def _open_session(
    conn: Conn, task_id: uuid.UUID, session_id: uuid.UUID
) -> Row:
    session = await _session(conn, task_id, session_id)
    if session['closed_at'] is not None:
        raise SessionClosed(str(session_id))
    return session


async def _stale(
    conn: Conn, session_id: uuid.UUID, stale_seconds: int
) -> bool:
    cursor = await conn.execute(
        'SELECT COALESCE(heartbeat_at, opened_at)'
        ' < NOW() - make_interval(secs => %s)'
        ' FROM tickets.sessions WHERE id = %s',
        (stale_seconds, session_id),
    )
    row = await cursor.fetchone()
    return bool(row and row[0])


async def _lock_agent(conn: Conn, agent_id: str) -> None:
    """Take the lock of the sessions of an agent, after the lock of the
    ticket. An answer of the agent to a request takes it too, so a new
    session of the agent cannot start between the check of
    :func:`_worked` and the answer (PRD H11)."""
    await conn.execute(
        'SELECT pg_advisory_xact_lock(hashtext(%s))',
        # The key of the previous release, which opens sessions too
        # during a rolling deploy (ADR 0028).
        (f'agent_runtime.sessions:{agent_id}',),
    )


async def _check_concurrency(
    conn: Conn,
    agent_id: str,
    task_id: uuid.UUID,
    max_concurrent: int,
) -> None:
    """Raise when ``max_concurrent`` other tasks of the agent run.

    A task runs when it has an open session. A new session on a task
    that already runs (for example after a harness restart) does not
    start a new concurrent task, so it always gets a place, even when
    the descendants of the task fill the cap. The count excludes
    ``task_id`` and the ancestors of ``task_id`` (its parent, up to the
    root): a parent that waits for its child keeps its session open, so
    a child of the same agent would otherwise never get a place. The
    siblings of the task and their descendants still count, so one
    chain cannot use more than ``max_concurrent`` places. The walk stops
    at the task of a workflow agent step: its parent (``parent_ticket``)
    does not wait for it, so an open session of that parent counts. It
    also stops at a swarm project run: its planner does not wait for it.

    The lock of :func:`_lock_agent` makes concurrent opens for one agent
    count one at a time, so two opens cannot both take the last place.
    """
    await _lock_agent(conn, agent_id)
    cursor = await conn.execute(
        'SELECT EXISTS (SELECT 1 FROM tickets.sessions'
        ' WHERE ticket_id = %s AND closed_at IS NULL)',
        (task_id,),
    )
    row = await cursor.fetchone()
    if row and row[0]:
        return
    cursor = await conn.execute(
        # UNION (not UNION ALL) stops the walk if parent_id makes a loop.
        'WITH RECURSIVE lineage (id) AS ('
        ' SELECT %s::uuid'
        ' UNION SELECT p.parent_id FROM tickets.tickets AS p'
        ' JOIN lineage AS l ON p.id = l.id'
        ' WHERE p.parent_id IS NOT NULL'
        " AND p.origin->>'workflow_run_id' IS NULL"
        ' AND p.origin_kind <> %s)'
        ' SELECT count(DISTINCT s.ticket_id) FROM tickets.sessions AS s'
        ' JOIN tickets.tickets AS t ON t.id = s.ticket_id'
        ' WHERE t.agent_id = %s AND s.closed_at IS NULL'
        ' AND s.ticket_id NOT IN (SELECT id FROM lineage)',
        (task_id, SWARM_RUN_ORIGIN, agent_id),
    )
    row = await cursor.fetchone()
    if row and row[0] >= max_concurrent:
        raise ConcurrencyLimit(agent_id)


async def _ledger_row(conn: Conn, task_id: uuid.UUID, key: str) -> Row | None:
    return await _fetch_one(
        conn,
        'SELECT * FROM tickets.budget_ledger'
        ' WHERE ticket_id = %s AND idempotency_key = %s',
        (task_id, key),
    )


async def _gate_cycle(
    conn: Conn,
    organization_id: str,
    dependent_id: uuid.UUID,
    prerequisite_id: uuid.UUID,
) -> bool:
    """Whether a gate of ``dependent_id`` on ``prerequisite_id`` makes a
    cycle: the prerequisite waits on the dependent through gates."""
    cursor = await conn.execute(
        _GATE_PATH, (prerequisite_id, organization_id, dependent_id)
    )
    return await cursor.fetchone() is not None


async def _request_open(conn: Conn, task_id: uuid.UUID) -> bool:
    """Whether the task has an open request that is not expired. An
    expired request waits for the sweeper to close it, but it does not
    block the task."""
    cursor = await conn.execute(
        'SELECT EXISTS (SELECT 1 FROM tickets.requests'
        " WHERE ticket_id = %s AND status = 'open'"
        ' AND (expires_at IS NULL OR expires_at > NOW()))',
        (task_id,),
    )
    row = await cursor.fetchone()
    return bool(row and row[0])


async def _unblock(write: _Write, reason: str, actor: Actor) -> None:
    """Move a ``blocked`` task on when no open request remains.

    With a session open, the task goes to ``running``: the harness works
    until its next boundary, where it reads a pause or a cancel. With no
    session open, it goes to ``queued``, or ``paused`` when its control
    value is ``pause``.
    """
    task = write.task
    if task['status'] != 'blocked' or await _request_open(
        write.conn, task['id']
    ):
        return
    if await _session_open(write.conn, task['id']):
        await _set_status(write, 'running', reason, actor)
    else:
        await _set_status(write, _IDLE_STATUS[task['control']], reason, actor)


def _jsonb(value: typing.Any) -> pg_json.Jsonb | None:
    return None if value is None else pg_json.Jsonb(value)


async def _fetch_one(
    conn: psycopg.AsyncConnection[typing.Any],
    query: typing.LiteralString,
    params: tuple[typing.Any, ...],
) -> Row | None:
    async with conn.cursor(row_factory=rows.dict_row) as cursor:
        await cursor.execute(query, params)
        return await cursor.fetchone()


async def _lock_trees(
    conn: Conn, organization_id: str, *, shared: bool = False
) -> None:
    """Lock the parents and the initiatives of the tickets of the
    organization against other changes, and against new children. A new
    child takes the lock ``shared``."""
    await conn.execute(
        'SELECT pg_advisory_xact_lock_shared(hashtextextended(%s, 0))'
        if shared
        else 'SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))',
        (f'imbi.api.tickets.parent:{organization_id}',),
    )


async def _initiative_id(
    conn: Conn, organization_id: str, key: str | None
) -> uuid.UUID | None:
    if key is None:
        return None
    cursor = await conn.execute(
        'SELECT id FROM tickets.initiatives'
        ' WHERE organization_id = %s AND key = %s',
        (organization_id, key),
    )
    row = await cursor.fetchone()
    if row is None:
        raise InitiativeNotFound(key)
    await _lock_active(conn, row[0])
    return typing.cast(uuid.UUID, row[0])


async def _new_initiative(
    conn: Conn, task: NewTask, parent_id: uuid.UUID | str | None
) -> tuple[uuid.UUID | None, str | None]:
    """Return the id and the key of the initiative of a new task: that of
    its parent, else the one that it names."""
    if parent_id is None:
        return await _initiative_id(
            conn, task.organization_id, task.initiative
        ), task.initiative
    cursor = await conn.execute(
        'SELECT initiative_id FROM tickets.tickets WHERE id = %s::uuid',
        (parent_id,),
    )
    row = await cursor.fetchone()
    if row is None or row[0] is None:
        return None, None
    try:
        return row[0], await _lock_active(conn, row[0])
    except InitiativeClosed:
        if task.parent is None:
            # A cancel of the initiative cancels the parent too.
            raise TaskClosed(task.origin_id) from None
        raise


async def _lock_active(conn: Conn, initiative_id: uuid.UUID) -> str:
    """Return the key of the initiative. Its status cannot change until
    the transaction ends.

    Raises:
        InitiativeClosed: The initiative is not active.

    """
    cursor = await conn.execute(
        'SELECT key, status FROM tickets.initiatives WHERE id = %s FOR SHARE',
        (initiative_id,),
    )
    key, status = await cursor.fetchone() or ('', 'cancelled')
    if status != 'active':
        raise InitiativeClosed(key)
    return str(key)


async def _move(
    conn: Conn,
    task_ids: list[uuid.UUID],
    initiative_id: uuid.UUID | None,
    key: str | None,
    actor: Actor,
    *,
    skip_gates: bool,
) -> list[_Write]:
    """Give the tasks and their descendants the initiative. Return the
    write of each task that changed, to publish after the commit. The
    caller has the lock of :func:`_lock_trees`. A task whose log is
    archived is sealed and gets no event.

    An open ticket that joins a process keeps its stage when the process
    has it, else it starts at the first one. A closed ticket does so when
    it reopens. ``skip_gates``: the caller is
    a person who can change the process, so the tickets can go around its
    gates.

    Except for the tickets that start, the number of statements does not
    depend on the number of tasks: the lock stops new child tickets in the
    organization.

    Raises:
        stages.GateOpen: A ticket would leave its process before a gate,
            and not ``skip_gates``.

    """
    cursor = await conn.execute(_MOVING, (task_ids, initiative_id))
    found = await cursor.fetchall()
    before: dict[uuid.UUID, str | None] = {r[0]: r[1] for r in found}
    left: set[uuid.UUID] = {r[2] for r in found if r[2] is not None}
    if not before:
        return []
    if not skip_gates:
        await _check_leave(conn, list(before))
    async with conn.cursor(row_factory=rows.dict_row) as cursor:
        await cursor.execute(
            'UPDATE tickets.tickets AS t SET initiative_id = %s,'  # noqa: S608
            ' facts = NULL, skipped_gates = NULL,'
            ' last_seq = last_seq'
            ' + CASE WHEN log_archived_at IS NULL THEN 1 ELSE 0 END,'
            ' updated_at = NOW() WHERE id = ANY(%s) RETURNING t.*, '
            + READ_COLUMNS,
            (initiative_id, list(before)),
        )
        tasks = await cursor.fetchall()
        logged = [t for t in tasks if t['log_archived_at'] is None]
        await cursor.execute(
            'INSERT INTO tickets.events (ticket_id, seq, event_id, type,'
            ' schema_version, actor_kind, actor_id, channel, at, payload)'
            " SELECT id, seq, event_id, 'initiative.changed', 1, %s, %s, %s,"
            ' NOW(), payload FROM unnest(%s::uuid[], %s::bigint[],'
            ' %s::uuid[], %s::jsonb[]) AS e (id, seq, event_id, payload)'
            ' RETURNING *',
            (
                actor.kind,
                actor.id,
                actor.channel,
                [t['id'] for t in logged],
                [t['last_seq'] for t in logged],
                [uuid.uuid4() for _ in logged],
                [
                    pg_json.Jsonb({'from': before[t['id']], 'to': key})
                    for t in logged
                ],
            ),
        )
        events = {e['ticket_id']: [e] for e in await cursor.fetchall()}
    # Wake the initiative that the tickets join and each one they leave.
    if actor.wakes_pm:
        for each in {i for i in (initiative_id, *left) if i is not None}:
            await wakes.wake(
                conn,
                tasks[0]['organization_id'],
                each,
                f'initiative.changed {len(tasks)} tickets',
            )
    moved = [
        _Write(
            conn, t, events.get(t['id'], []), by_person=actor.kind == 'human'
        )
        for t in tasks
    ]
    process = await _process_of(conn, initiative_id)
    if process is None:
        for write in moved:
            await _set_deciding(write, False)
        return moved
    table = process['stages']
    for write in moved:
        was = stages.current(write.task)
        write.task = task = await _fetch_task(conn, write.task['id'])
        if stages.current(task) != was:
            continue  # The end of one before it released it, and moved it.
        if not follows_process(task['origin_kind'], task['origin']):
            continue
        at = stages.index(table, stages.current(task))
        if at < 0 or (not skip_gates and stages.gate_between(table, 0, at)):
            at = -1
        elif table[at]['exit'] != 'decision':
            await _set_deciding(write, False)
            continue
        if task['status'] != 'closed':
            await _enter(write, process, max(at, 0), actor)
        elif at < 0 and task['log_archived_at'] is None:
            # A reopen then starts it at the first stage.
            await _set_stage(write, None, actor)
        write.task = await _fetch_task(conn, task['id'])
    return moved


async def _publish_moved(moved: list[_Write]) -> None:
    """Publish the writes of :func:`_move`. Most of them have only the
    event of the move, so these go together."""
    await log.publish_many(
        [(w.task, w.events) for w in moved if len(w.events) < 2]
    )
    for write in moved:
        if len(write.events) > 1:
            await _publish(write)


async def _check_leave(conn: Conn, task_ids: list[uuid.UUID]) -> None:
    """Raise :class:`stages.GateOpen` when one of the tickets has a gate
    of its process before it. A ticket that is done has none."""
    async with conn.cursor(row_factory=rows.dict_row) as cursor:
        await cursor.execute(
            'SELECT initiative_id, origin_kind, origin, custom_fields,'
            ' skipped_gates FROM tickets.tickets WHERE id = ANY(%s)'
            ' AND NOT coalesce(outcome = ANY(%s), false)',
            (task_ids, list(DONE_OUTCOMES)),
        )
        tasks = await cursor.fetchall()
        await cursor.execute(
            'SELECT id, stages, record_only FROM tickets.initiatives'
            ' WHERE id = ANY(%s)'
            # A change of the process waits for the move.
            ' ORDER BY id FOR SHARE',
            (list({t['initiative_id'] for t in tasks}),),
        )
        tables = {
            i['id']: i['stages']
            for i in await cursor.fetchall()
            if not i['record_only']
        }
        for task in tasks:
            table = tables.get(task['initiative_id'], [])
            at = min(
                [
                    stages.index(table, stages.current(task)),
                    *stages.skipped(table, task),
                ]
            )
            if follows_process(task['origin_kind'], task['origin']) and (
                gate := stages.gate_between(table, at, len(table))
            ):
                raise stages.GateOpen(f'stage {gate!r} has no approval yet')


async def _lock_parent(conn: Conn, task: NewTask) -> Row | None:
    """Lock and return the parent that ``task.parent`` names, if any.

    It is locked as a parent move locks it: it cannot go while its
    child is made, and its events stay in order.

    Raises:
        ParentNotFound: The parent is not in the organization.
        ValueError: The origin of ``task`` is a ticket too.

    """
    if task.parent or task.origin_kind in CHILD_ORIGIN_KINDS:
        # A change of the initiative of the parent waits for this, so it
        # also finds the new child.
        await _lock_trees(conn, task.organization_id, shared=True)
    if task.parent is None:
        return None
    if task.origin_kind in CHILD_ORIGIN_KINDS:
        raise ValueError('a child origin takes its parent from it')
    parent = await _fetch_one(
        conn,
        _SELECT_TASKS + ' WHERE organization_id = %s AND short_id = %s'
        ' FOR UPDATE',
        (task.organization_id, task.parent),
    )
    if parent is None:
        raise ParentNotFound(task.parent)
    return parent


async def _note_child(
    conn: Conn, parent: Row | None, child: Row, actor: Actor
) -> list[tuple[Row, list[Row]]]:
    """Write ``child.created`` on the locked ``parent`` of a new ticket.

    Return the parent with its new ``last_seq`` and the event, to
    publish after the commit. A parent whose log is archived is sealed
    and gets no event.
    """
    if parent is None or parent['log_archived_at'] is not None:
        return []
    event = await _append_event(
        conn,
        parent['id'],
        'child.created',
        {'child': child['short_id'], 'title': child['title']},
        actor,
    )
    return [(await _fetch_task(conn, parent['id']), [event])]


async def _fetch_task(
    conn: psycopg.AsyncConnection[typing.Any], task_id: uuid.UUID
) -> Row:
    row = await _fetch_one(
        conn,
        _SELECT_TASKS + ' WHERE id = %s',
        (task_id,),
    )
    if row is None:  # pragma: no cover - read inside the write transaction
        raise TaskNotFound(str(task_id))
    return row


async def _lock_task(
    conn: psycopg.AsyncConnection[typing.Any],
    organization_id: str,
    short_id: str,
    *,
    closed: bool | None = False,
) -> Row:
    """Lock and return an open task, for a change in this transaction.

    With ``closed``, the task must be closed instead; with ``None``, it
    can have any status.
    """
    task = await _fetch_one(
        conn,
        _SELECT_TASKS
        + ' WHERE organization_id = %s AND short_id = %s FOR UPDATE',
        (organization_id, short_id),
    )
    if task is None:
        raise TaskNotFound(short_id)
    if closed and task['status'] != 'closed':
        raise TaskOpen(short_id)
    if closed is False and task['status'] == 'closed':
        raise TaskClosed(short_id)
    return task


async def _lock_tasks(
    conn: Conn, organization_id: str, short_ids: list[str]
) -> list[Row]:
    """Lock and return tasks in the order of ``short_ids``, closed or
    not."""
    async with conn.cursor(row_factory=rows.dict_row) as cursor:
        await cursor.execute(
            _SELECT_TASKS
            + ' WHERE organization_id = %s AND short_id = ANY(%s)'
            ' ORDER BY array_position(%s, short_id) FOR UPDATE',
            (organization_id, short_ids, short_ids),
        )
        tasks = await cursor.fetchall()
    found = {task['short_id'] for task in tasks}
    for short_id in short_ids:
        if short_id not in found:
            raise TaskNotFound(short_id)
    return tasks


def _json_row(row: Row) -> Row:
    """Return a relation row as event payload: ids and times as text.

    The keys keep the column names of ADR 0020 (``task_id``,
    ``dependent_task_id``), so that the payloads of logged events do not
    change with the rename of ADR 0028.
    """
    return {
        key.replace('ticket', 'task'): value.isoformat()
        if isinstance(value, datetime.datetime)
        else str(value)
        if isinstance(value, uuid.UUID)
        else value
        for key, value in row.items()
    }


def _dependency_payload(relate: _Relate, row: Row) -> abc.Callable[[Row], Row]:
    """Return the payload of a dependency event on each task: the row,
    the short ids of both tasks, and the side of the task."""
    short_ids = {task['id']: task['short_id'] for task in relate.tasks}
    common: Row = {
        **_json_row(row),
        'dependent_short_id': short_ids[row['dependent_ticket_id']],
        'prerequisite_short_id': short_ids[row['prerequisite_ticket_id']],
    }
    return lambda task: {
        **common,
        'side': (
            'dependent'
            if task['id'] == row['dependent_ticket_id']
            else 'prerequisite'
        ),
    }


def _initiative(task: Row) -> Row:
    return typing.cast(Row, task.get('initiative') or {})


def effective_roles(task: Row) -> dict[str, str]:
    """Return the people in the roles of the ticket: its own, else those
    of its initiative (ADR 0038)."""
    return {
        **_initiative(task).get('roles', {}),
        **(task.get('roles') or {}),
    }


async def _check_roles(write: _Write, roles_read: Row | None) -> None:
    """Raise when the roles of the locked task, with those of its
    initiative, are not the roles that the caller read."""
    if roles_read is None:
        return
    task = write.task
    if task['initiative_id'] is not None:
        # The read of the task can be older than its lock, so read the
        # roles of the initiative again. They stay until the commit.
        cursor = await write.conn.execute(
            'SELECT roles FROM tickets.initiatives WHERE id = %s FOR SHARE',
            (task['initiative_id'],),
        )
        row = await cursor.fetchone()
        roles: Row = row[0] if row else {}
        task = {**task, 'initiative': {'roles': roles}}
    if effective_roles(task) != roles_read:
        raise RolesChanged(task['short_id'])


def _holder(row: Row) -> str | None:
    """The email of the person or the id of the agent that holds a
    ticket."""
    held: str | None = (
        row['assignee']
        if row['assignee_kind'] == 'person'
        else row['agent_id']
    )
    return held


async def _write_outbox(
    conn: Conn,
    task: Row,
    before: Row | None,
    by_person: bool,
    review: tuple[str, str | None] | None = None,
) -> bool:
    """Write the ``trigger_outbox`` row of a creation (``before`` is
    ``None``) or a status change of ``task`` from the row ``before``, in
    its transaction, so its ``ticket_state_changed`` runs start even
    when the change hook fails. ``by_person``: a person made the
    change.

    The row keeps the outcome and reason of a close, or ``review`` of a
    ticket that goes to ``needs_review``, and who held the ticket
    before and after. Its agent is the agent that held the ticket at
    the change: the agent before a hand-off to a person.

    Most changes start no run, so the row is written only when the
    outbox filter says the org can start one. Return whether it was.
    """
    if _outbox_filter is None or not await _outbox_filter(
        conn, task['organization_id']
    ):
        return False
    outcome: str | None = None
    reason: str | None = None
    if task['status'] == 'closed':
        outcome, reason = task['outcome'], task['outcome_reason']
    elif task['status'] == 'needs_review' and review is not None:
        outcome, reason = review
    agent_id = task['agent_id']
    if agent_id is None and before is not None:
        agent_id = before['agent_id']
    # clock_timestamp(), not the NOW() default: a binding that the
    # filter sees can be activated after this transaction started, and
    # the trigger skips a change older than the binding.
    await conn.execute(
        'INSERT INTO tickets.trigger_outbox'
        ' (ticket_id, from_state, to_state, outcome, reason, agent_id,'
        ' from_assignee_kind, from_assignee, to_assignee_kind,'
        ' to_assignee, by_person, created_at)'
        ' VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,'
        ' clock_timestamp())',
        (
            task['id'],
            None if before is None else before['status'],
            task['status'],
            outcome,
            reason,
            agent_id,
            None if before is None else before['assignee_kind'],
            None if before is None else _holder(before),
            task['assignee_kind'],
            _holder(task),
            by_person,
        ),
    )
    return True


async def _write_comment_outbox(conn: Conn, task: Row, turn: Row) -> bool:
    """Write the ``comment_outbox`` row of a person's ``turn`` on
    ``task``, in its transaction, so its ``ticket_commented`` runs start
    even when the change hook fails. The row copies the comment: the
    log of a ticket that closes is archived, maybe before the runs
    start. Written only when the comment filter says the org can start
    one. Return whether it was."""
    if _comment_filter is None or not await _comment_filter(
        conn, task['organization_id']
    ):
        return False
    # clock_timestamp(), as in _write_outbox.
    await conn.execute(
        'INSERT INTO tickets.comment_outbox'
        ' (ticket_id, seq, status, body, author, channel, created_at)'
        ' VALUES (%s, %s, %s, %s, %s, %s, clock_timestamp())',
        (
            task['id'],
            turn['seq'],
            task['status'],
            turn['payload']['body'],
            turn['actor_id'],
            turn['channel'],
        ),
    )
    return True


def same_value(a: typing.Any, b: typing.Any) -> bool:
    """Return whether two field values are equal, with ``True`` not
    equal to ``1``, also inside lists and objects."""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, dict) and isinstance(b, dict):
        left = typing.cast(dict[str, typing.Any], a)
        right = typing.cast(dict[str, typing.Any], b)
        return left.keys() == right.keys() and all(
            same_value(v, right[k]) for k, v in left.items()
        )
    if isinstance(a, list) and isinstance(b, list):
        return _same_items(a, b)
    return bool(a == b)


def _same_items(a: typing.Any, b: typing.Any) -> bool:
    """Return whether two lists hold the same values
    (:func:`same_value`)."""
    return len(a) == len(b) and all(
        same_value(a[i], b[i]) for i in range(len(a))
    )


def field_changes(old: Row, new: Row) -> list[Row]:
    """Return ``{field, from, to}`` for each custom field whose value
    differs between ``old`` and ``new``, by field name. A missing field
    is ``None``."""
    return [
        {'field': field, 'from': old.get(field), 'to': new.get(field)}
        for field in sorted(old.keys() | new.keys())
        if not same_value(old.get(field), new.get(field))
    ]


@dataclasses.dataclass(frozen=True)
class _Labels:
    """The labels of a ticket before and after a write."""

    old: list[str]
    new: list[str]

    def changes(self) -> Row | None:
        """Return ``{added, removed}``, or ``None`` when no label was
        added or removed."""
        added = [label for label in self.new if label not in self.old]
        removed = [label for label in self.old if label not in self.new]
        if not added and not removed:
            return None
        return {'added': added, 'removed': removed}


async def _allows(
    conn: Conn, task: Row, outbox_filter: OutboxFilter | None
) -> bool:
    """Return whether ``outbox_filter`` says the org of ``task`` can
    start a run."""
    return outbox_filter is not None and await outbox_filter(
        conn, task['organization_id']
    )


async def _write_fields_outbox(
    conn: Conn,
    task: Row,
    by_person: bool,
    old: Row,
    new: Row,
    labels: _Labels | None = None,
) -> bool:
    """Write the ``fields_outbox`` row of a write that changed the custom
    fields of ``task`` from ``old`` to ``new``, or its ``labels``, in
    its transaction, so its ``ticket_fields_changed`` and
    ``ticket_labels_changed`` runs start even when the change hook
    fails. ``by_person``: a person made the write. Each part is
    written only when it changed and its filter says the org can start
    a run; the row only when a part is. Return whether it was."""
    changes = field_changes(old, new)
    if changes and not await _allows(conn, task, _fields_filter):
        changes = []
    label_changes = None if labels is None else labels.changes()
    if label_changes is not None and not await _allows(
        conn, task, _labels_filter
    ):
        label_changes = None
    if not changes and label_changes is None:
        return False
    # clock_timestamp(), as in _write_outbox.
    await conn.execute(
        'INSERT INTO tickets.fields_outbox'
        ' (ticket_id, status, changes, labels, by_person, created_at)'
        ' VALUES (%s, %s, %s, %s, %s, clock_timestamp())',
        (
            task['id'],
            task['status'],
            pg_json.Jsonb(changes),
            None if label_changes is None else pg_json.Jsonb(label_changes),
            by_person,
        ),
    )
    return True


async def _claimed(conn: Conn, task: Row) -> bool:
    """Whether the agent of an agent ticket claimed it. A claim locks
    the ticket row, so under that lock this does not change."""
    if task['assignee_kind'] != 'agent':
        return False
    if task['status'] not in ('held', 'queued'):
        return True
    cursor = await conn.execute(
        'SELECT 1 FROM harness.claims k JOIN harness.chains c'
        ' ON c.root_ticket_id = k.chain_id AND c.attempt = k.attempt'
        ' WHERE k.ticket_id = %s',
        (task['id'],),
    )
    return await cursor.fetchone() is not None


async def _update_task(
    conn: psycopg.AsyncConnection[typing.Any],
    task_id: uuid.UUID,
    changes: Row,
) -> Row:
    statement = sql.SQL(
        'UPDATE tickets.tickets AS t SET {sets}, updated_at = NOW()'  # noqa: S608
        ' WHERE id = %s RETURNING t.*, ' + READ_COLUMNS
    ).format(
        sets=sql.SQL(', ').join(
            sql.SQL('{col} = %s').format(col=sql.Identifier(col))
            for col in changes
        )
    )
    async with conn.cursor(row_factory=rows.dict_row) as cursor:
        await cursor.execute(statement, [*changes.values(), task_id])
        row = await cursor.fetchone()
    if row is None:  # pragma: no cover - the row is locked
        raise TaskNotFound(str(task_id))
    return row


async def _has_comment(conn: Conn, task_id: uuid.UUID, key: str) -> bool:
    cursor = await conn.execute(
        'SELECT EXISTS (SELECT 1 FROM tickets.events'
        " WHERE ticket_id = %s AND type = 'turn'"
        " AND payload ->> 'comment_key' = %s)",
        (task_id, key),
    )
    row = await cursor.fetchone()
    return bool(row and row[0])


async def _cancel_reason(conn: Conn, task_id: uuid.UUID) -> str:
    """Return the ``outcome_reason`` of a cancel that waited on a session.

    It is the reason of the last ``control.changed`` event (the cancel),
    else :data:`CANCELLED_WITH_SESSION`.
    """
    cursor = await conn.execute(
        "SELECT payload ->> 'reason' FROM tickets.events"
        " WHERE ticket_id = %s AND type = 'control.changed'"
        ' ORDER BY seq DESC LIMIT 1',
        (task_id,),
    )
    row = await cursor.fetchone()
    return (row and row[0]) or CANCELLED_WITH_SESSION


async def _session_open(
    conn: psycopg.AsyncConnection[typing.Any], task_id: uuid.UUID
) -> bool:
    cursor = await conn.execute(
        'SELECT EXISTS (SELECT 1 FROM tickets.sessions'
        ' WHERE ticket_id = %s AND closed_at IS NULL)',
        (task_id,),
    )
    row = await cursor.fetchone()
    return bool(row and row[0])


#: An escaped backslash (kept) or a JSON ``\u0000`` escape.
_NUL_ESCAPE = re.compile(r'(\\\\)|\\u0000')


def _dumps_without_nul(value: typing.Any) -> str:
    """Dump ``value`` as JSON with each NUL replaced by U+FFFD.

    PostgreSQL ``jsonb`` cannot hold NUL, and agent output can have it.
    """
    text = json.dumps(value)
    if '\\u0000' not in text:
        return text
    return _NUL_ESCAPE.sub(lambda m: m[1] or '\\ufffd', text)


async def _append_event(
    conn: Conn,
    task_id: uuid.UUID,
    event_type: str,
    payload: Row,
    actor: Actor,
    *,
    event_id: uuid.UUID | None = None,
    session_id: uuid.UUID | None = None,
    schema_version: int = 1,
    at: datetime.datetime | None = None,
) -> Row:
    """Write one event with the next ``seq`` of the task; return it.

    ``event_id`` defaults to a new UUID.

    ``at`` is the time the event happened. The default is the start of
    the transaction.
    """
    cursor = await conn.execute(
        'UPDATE tickets.tickets SET last_seq = last_seq + 1'
        ' WHERE id = %s RETURNING last_seq, organization_id,'
        ' initiative_id, short_id',
        (task_id,),
    )
    row = await cursor.fetchone()
    if row is None:  # pragma: no cover - callers hold the task
        raise TaskNotFound(str(task_id))
    seq, org, initiative_id, short_id = row
    if initiative_id and wakes.wakes(event_type, payload, actor):
        await wakes.wake(
            conn,
            org,
            initiative_id,
            f'{event_type} {short_id}',
            wakes.due(event_type),
        )
    event = await _fetch_one(
        conn,
        'INSERT INTO tickets.events (ticket_id, seq, event_id, type,'
        ' schema_version, actor_kind, actor_id, channel, session_id, at,'
        ' payload) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s,'
        ' COALESCE(%s, NOW()), %s) RETURNING *',
        (
            task_id,
            seq,
            event_id or uuid.uuid4(),
            event_type,
            schema_version,
            actor.kind,
            actor.id,
            actor.channel,
            session_id,
            at,
            pg_json.Jsonb(payload, dumps=_dumps_without_nul),
        ),
    )
    if event is None:  # pragma: no cover - RETURNING always yields a row
        raise RuntimeError('event insert returned no row')
    return event


def _event_value(value: typing.Any) -> typing.Any:
    """Return a column value as JSON for an event payload."""
    return value.isoformat() if isinstance(value, datetime.date) else value


#: The backlog tickets of an org other than one, for :func:`_rank_after`.
_BACKLOG = 'organization_id = %s AND status = ANY(%s) AND id <> %s'


def _placed_by(actor: Actor) -> typing.Literal['person', 'agent']:
    return 'person' if actor.kind == 'human' else 'agent'


def _check_placement(task: Row, actor: Actor) -> None:
    if task['rank_placed_by'] == 'person' and _placed_by(actor) == 'agent':
        raise PlacedByPerson(task['short_id'])


async def _rank_after(
    conn: Conn, organization_id: str, task_id: uuid.UUID, after: str | None
) -> float:
    """Return the rank that puts a task right after the backlog task
    ``after``, or first; see :meth:`TicketStore.rank`.

    Raises:
        TaskNotFound: ``after`` is not a backlog task of the org.

    """
    backlog = (organization_id, list(BACKLOG_STATUSES), task_id)

    async def value(
        query: typing.LiteralString, *args: typing.Any
    ) -> typing.Any:
        cursor = await conn.execute(query, (*backlog, *args))
        found = await cursor.fetchone()
        return found[0] if found else None

    above = (
        await _ranked_above(conn, organization_id, task_id, after)
        if after is not None
        else []
    )
    if not above:
        first = await value(
            'SELECT min(backlog_rank) FROM tickets.tickets WHERE ' + _BACKLOG  # noqa: S608
        )
        return 0.0 if first is None else float(first) - 1.0
    lo = above[-1]['backlog_rank']
    if lo is None:
        # Rank the unranked tickets down to the anchor, in the order
        # that the backlog shows them, after the ranked ones. Nobody chose
        # these places: they have no event, and agents can move them.
        last = await value(
            'SELECT coalesce(max(backlog_rank), 0) FROM tickets.tickets'  # noqa: S608
            ' WHERE ' + _BACKLOG
        )
        unranked = [r['id'] for r in above if r['backlog_rank'] is None]
        await conn.execute(
            'UPDATE tickets.tickets AS t SET backlog_rank = %s + s.n'
            ' FROM unnest(%s::uuid[]) WITH ORDINALITY AS s(id, n)'
            ' WHERE t.id = s.id',
            (last, unranked),
        )
        lo = float(last) + len(unranked)
    hi = await value(
        'SELECT min(backlog_rank) FROM tickets.tickets WHERE '  # noqa: S608
        + _BACKLOG
        + ' AND backlog_rank > %s',
        lo,
    )
    if hi is None:
        return float(lo) + 1.0
    if hi - lo >= _MIN_RANK_GAP:
        return float(lo + hi) / 2
    # ponytail: renumbers every ranked ticket of the org; fine for
    # backlogs of thousands, use a text rank (LexoRank) past that.
    # The moved task is renumbered too, so its stored rank shows its
    # old position in the new numbers.
    await conn.execute(
        'UPDATE tickets.tickets AS t SET backlog_rank = s.n'
        ' FROM (SELECT id, row_number() OVER (ORDER BY backlog_rank,'
        ' created_at, id) AS n FROM tickets.tickets'
        ' WHERE organization_id = %s AND status = ANY(%s)'
        ' AND backlog_rank IS NOT NULL) AS s'
        ' WHERE t.id = s.id',
        backlog[:2],
    )
    return await _rank_after(conn, organization_id, task_id, after)


async def _ranked_above(
    conn: Conn, organization_id: str, task_id: uuid.UUID, after: str
) -> list[Row]:
    """Return the backlog tickets that a task placed after ``after`` goes
    behind, in the order of work, each with its ``backlog_rank``.

    The last one is the anchor. The rank orders the tickets of an
    initiative, and the pools with each other, but not two initiatives in
    one pool, which take turns. So when ``after`` is of another
    initiative, the anchor is the closest ticket above it that the rank
    can compare. Critical and held tickets take no turns, so the rank
    compares those of all initiatives.

    Raises:
        TaskNotFound: ``after`` is not a backlog task of the org.

    """
    order = await backlog_order.Backlog.read(conn, organization_id)
    async with conn.cursor(row_factory=rows.dict_row) as cursor:
        await cursor.execute(
            sql.SQL(
                'SELECT t.id, t.short_id, t.backlog_rank, q.pool,'
                ' q.initiative_id, q.band FROM ({}) AS q'
                ' JOIN tickets.tickets AS t ON t.id = q.ticket_id'
                ' ORDER BY q.turn'
            ).format(order.query())
        )
        found = await cursor.fetchall()
    task = next((r for r in found if r['id'] == task_id), None)
    others = [r for r in found if r['id'] != task_id]
    end = next(
        (n for n, r in enumerate(others, 1) if r['short_id'] == after), None
    )
    if end is None:
        raise TaskNotFound(after)
    task = task or others[end - 1]
    above = [r for r in others[:end] if r['band'] == task['band']]
    # Critical and held tickets take no turns, so they compare by rank.
    while (
        above
        and task['band'] == 1
        and above[-1]['pool'] == task['pool']
        and above[-1]['initiative_id'] != task['initiative_id']
    ):
        above.pop()
    return above


def escape_like(value: str) -> str:
    return value.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
