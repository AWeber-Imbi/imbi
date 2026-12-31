"""The ticket reads and writes of the ``get_ticket``,
``update_ticket``, and ``create_ticket`` workflow steps.

The engine-only routes of :mod:`imbi.api.endpoints.workflow_runs` call
these. Each write goes through :class:`imbi.api.tickets.TicketStore`,
as the ticket routes do for a person, so it writes the same events and
starts the same ``ticket_state_changed`` runs. One exception: the
actor of a workflow comment is the ``system`` service account, so
:meth:`TicketStore.reply` starts no ``ticket_commented`` run for it.
"""

import asyncio
import dataclasses
import datetime
import http
import logging
import re
import typing
import uuid
from collections import abc

import fastapi
import pydantic

from imbi.api import tickets as ticket_store
from imbi.api.endpoints import pull_requests as pr_endpoints
from imbi.api.endpoints import tickets as ticket_routes
from imbi.api.tickets import custom_fields, owners, stages
from imbi.api.tickets import store as ticket_rows
from imbi.api.workflows import tickets as workflow_tickets
from imbi.common import clickhouse, graph
from imbi.common import deployments as deployment_nodes
from imbi.common.labels import normalize_label, normalize_labels
from imbi.common.workflows.registry import create_ticket as create_step
from imbi.common.workflows.registry import get_ticket as get_step
from imbi.common.workflows.registry import update_ticket as update_step

LOGGER = logging.getLogger(__name__)

STAGE_FIELD = update_step.STAGE_FIELD

#: The most pull requests that :func:`pull_requests` returns.
MAX_PULL_REQUESTS = 50

#: ``owner/name`` and the number of a GitHub pull request URL.
_PR_URL = re.compile(r'^https?://[^/]+/([^/]+/[^/]+)/pull/(\d+)')

_PROJECTS_QUERY: typing.LiteralString = """
MATCH (p:Project)-[:OWNED_BY]->(:Team)
      -[:BELONGS_TO]->(:Organization {{id: {org}}})
RETURN p.id AS id
"""

_PROJECT_ENVIRONMENTS_QUERY: typing.LiteralString = """
MATCH (p:Project)-[:DEPLOYED_IN]->(e:Environment)
WHERE p.id IN {projects}
RETURN p.id AS project, e.slug AS slug,
       coalesce(e.sort_order, 0) AS sort_order,
       coalesce(e.terminal, false) AS terminal
"""

_LabelList: pydantic.TypeAdapter[list[str]] = pydantic.TypeAdapter(
    ticket_routes.Labels
)
_RoleChanges: pydantic.TypeAdapter[dict[str, str | None]] = (
    pydantic.TypeAdapter(ticket_routes.RoleChanges)
)


def _unprocessable(error: str, message: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=422, detail={'error': error, 'message': message}
    )


def _conflict(error: str, message: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=409, detail={'error': error, 'message': message}
    )


def not_found(ticket: str) -> fastapi.HTTPException:
    return _unprocessable(
        'ticket_not_found', f'The organization has no ticket {ticket!r}'
    )


# --- get_ticket ---------------------------------------------------------


async def read(
    db: graph.Graph, tasks: ticket_store.TicketStore, org_id: str, ticket: str
) -> dict[str, typing.Any]:
    """Return the output of a ``get_ticket`` step.

    Raises:
        422: ``ticket_not_found``.
        503: ``pull_requests_unavailable``: ClickHouse did not answer.

    """
    task = await tasks.get(org_id, ticket.upper())
    if task is None:
        raise not_found(ticket)
    attributes, session_open, run_status, found = await asyncio.gather(
        workflow_tickets.attributes(db, task),
        tasks.session_open(task['id']),
        tasks.workflow_run_status(org_id, task),
        pull_requests(db, tasks, org_id, task),
    )
    return get_step.Output.model_validate(
        {
            **attributes,
            'task_id': task['short_id'],
            'status': task['status'],
            'outcome': task['outcome'],
            'outcome_reason': task['outcome_reason'],
            'description': task['description'],
            'origin_kind': task['origin_kind'],
            'owner': task['owner'],
            'assignee_kind': task['assignee_kind'],
            'assignee': task['assignee'],
            'stage': stages.current(task),
            'session_open': session_open,
            'workflow_run_status': run_status,
            'pull_requests': found,
        }
    ).model_dump(mode='json')


def _from_url(url: str) -> dict[str, typing.Any]:
    match = _PR_URL.match(url)
    return {
        'url': url,
        'repo': match.group(1) if match else None,
        'number': int(match.group(2)) if match else None,
    }


def key_pattern(short_id: str) -> str:
    """Return the RE2 pattern of a ticket key in a pull request title
    or branch:
    ``T-12`` but not ``T-123`` or ``XT-12``, in any case, as the
    ``deployment_recorded`` and ``release_recorded`` triggers read
    keys."""
    prefix, _, number = short_id.partition('-')
    return rf'(?i)(^|[^A-Za-z0-9]){prefix}-0*{int(number)}([^A-Za-z0-9]|$)'


def _state(row: dict[str, typing.Any]) -> get_step.PullRequestState:
    if row['merged']:
        return 'merged'
    if row['state'] == 'closed':
        return 'closed'
    return 'draft' if row['draft'] else 'open'


async def pull_requests(
    db: graph.Graph,
    tasks: ticket_store.TicketStore,
    org_id: str,
    task: dict[str, typing.Any],
) -> list[dict[str, typing.Any]]:
    """Return the pull requests of a ticket: its ``pull_request`` links,
    then the stored pull requests of the organization's projects whose
    title or head branch carries the short id of the ticket. Each
    merged one has the environments that it reached
    (:func:`_environments`), and each has the environments of its
    projects in promotion order (:func:`_project_environments`).

    Raises:
        503: ``pull_requests_unavailable``: ClickHouse did not answer.

    """
    # Only the links that fit in the response, so the query reads
    # the stored row of each one.
    linked: dict[str, str] = {}
    for link in await tasks.links(org_id, task['id'], 'pull_request'):
        linked.setdefault(
            ticket_rows.url_key(str(link['url'])), str(link['url'])
        )
    links = list(linked.values())[:MAX_PULL_REQUESTS]
    project_ids = [
        str(graph.parse_agtype(row['id']))
        for row in await db.execute(_PROJECTS_QUERY, {'org': org_id}, ['id'])
    ]
    rows: list[dict[str, typing.Any]] = []
    if project_ids:
        try:
            rows = await clickhouse.query(
                'SELECT project_id, pr_number, url, state, draft, merged,'
                ' merged_at,'
                # Projects that share a repository each have a row of
                # its pull requests: keep every project of the URL for
                # the environments.
                ' groupUniqArray(project_id)'
                ' OVER (PARTITION BY lower(url)) AS project_ids,'
                # One of those rows can be from before the column.
                ' max(merge_commit_sha)'
                ' OVER (PARTITION BY lower(url)) AS merge_sha'
                ' FROM pull_requests FINAL'
                ' WHERE project_id IN (SELECT project_id FROM project_ids)'
                ' AND (match(title, {pattern:String})'
                ' OR match(head_ref, {pattern:String})'
                ' OR lower(url) IN {urls:Array(String)})'
                # Linked pull requests first, so the limit keeps them.
                ' ORDER BY lower(url) IN {urls:Array(String)} DESC,'
                ' created_at, pr_id'
                # One row per URL, so the limit counts pull requests.
                ' LIMIT 1 BY lower(url) LIMIT {limit:UInt32}',
                {
                    'pattern': key_pattern(task['short_id']),
                    'urls': [ticket_rows.url_key(url) for url in links],
                    'limit': MAX_PULL_REQUESTS,
                },
                project_ids=[(p,) for p in project_ids],
            )
        except Exception as e:
            LOGGER.exception(
                'Could not read the pull requests of %s', task['short_id']
            )
            raise fastapi.HTTPException(
                status_code=503,
                detail={
                    'error': 'pull_requests_unavailable',
                    'retry': True,
                    'message': 'The pull requests are not available',
                },
            ) from e
    reached, chains = await asyncio.gather(
        _environments(db, rows), _project_environments(db, rows)
    )
    found: dict[str, dict[str, typing.Any]] = {
        ticket_rows.url_key(url): {
            **_from_url(url),
            'state': None,
            'environments': [],
            'project_environments': [],
        }
        for url in links
    }
    for row in rows:
        merged_at = _merged_at(row)
        key = ticket_rows.url_key(str(row['url']))
        found[key] = {
            **_from_url(str(row['url'])),
            'number': int(row['pr_number']),
            'state': _state(row),
            'merged_at': merged_at.isoformat() if merged_at else None,
            'merge_sha': row.get('merge_sha') or None,
            'environments': reached.get(key, []),
            'project_environments': chains.get(key, []),
        }
    return list(found.values())[:MAX_PULL_REQUESTS]


def _merged_at(row: dict[str, typing.Any]) -> datetime.datetime | None:
    value: datetime.datetime | None = row.get('merged_at')
    if not row['merged'] or value is None:
        return None
    return deployment_nodes.as_utc(value)


def _projects_of(row: dict[str, typing.Any]) -> set[str]:
    """Return the projects that store the pull request of ``row``."""
    projects: list[typing.Any] = row.get('project_ids') or []
    return {str(p) for p in projects} | {str(row['project_id'])}


async def _environments(
    db: graph.Graph, rows: list[dict[str, typing.Any]]
) -> dict[str, list[str]]:
    """Return the slugs of the environments that each merged pull
    request reached, by normalized URL.

    Imbi stores no commit ancestry, so this is by time, as the pending
    deploy view reads it: an environment holds a merge when its
    current deployment (the newest success) of the project started at
    or after the merge. A pull request of a repository that several
    projects share reaches the environments of each of them
    (``project_ids``).
    """
    merged = [
        (row, _projects_of(row), at) for row in rows if (at := _merged_at(row))
    ]
    if not merged:
        return {}
    states = await deployment_nodes.current_and_latest_from_state(
        db, sorted({p for _, projects, _ in merged for p in projects})
    )
    reached: dict[str, list[str]] = {}
    for row, projects, at in merged:
        slugs = sorted(
            {
                str(state.environment.get('slug'))
                for state in states
                if state.project_id in projects
                and state.current is not None
                and state.environment.get('slug')
                and deployment_nodes.started_at(state.current) >= at
            }
        )
        reached[ticket_rows.url_key(str(row['url']))] = slugs
    return reached


async def _project_environments(
    db: graph.Graph, rows: list[dict[str, typing.Any]]
) -> dict[str, list[dict[str, typing.Any]]]:
    """Return the environments of the projects of each pull request,
    by normalized URL, in promotion order: ``sort_order``, then slug.

    Each is ``{slug, terminal}``. A pull request of a repository that
    several projects share has the union of their environments. One
    query reads the environments of every project of ``rows``.
    """
    projects = sorted({p for row in rows for p in _projects_of(row)})
    if not projects:
        return {}
    by_project: dict[str, dict[str, tuple[int, bool]]] = {}
    for env in await db.execute(
        _PROJECT_ENVIRONMENTS_QUERY,
        {'projects': projects},
        ['project', 'slug', 'sort_order', 'terminal'],
    ):
        slug = graph.parse_agtype(env['slug'])
        if not slug:
            continue
        project = str(graph.parse_agtype(env['project']))
        by_project.setdefault(project, {})[str(slug)] = (
            int(graph.parse_agtype(env['sort_order']) or 0),
            bool(graph.parse_agtype(env['terminal'])),
        )
    chains: dict[str, list[dict[str, typing.Any]]] = {}
    for row in rows:
        union: dict[str, tuple[int, bool]] = {}
        for project in _projects_of(row):
            union.update(by_project.get(project, {}))
        chains[ticket_rows.url_key(str(row['url']))] = [
            {'slug': slug, 'terminal': terminal}
            for slug, (_, terminal) in sorted(
                union.items(), key=lambda item: (item[1][0], item[0])
            )
        ]
    return chains


# --- update_ticket ------------------------------------------------------


_WRITE_ERRORS: dict[type[Exception], str] = {
    ticket_store.TaskClosed: 'ticket_closed',
    ticket_store.SessionOpen: 'session_open',
    ticket_store.ChainPinned: 'chain_pinned',
    ticket_store.CancelPending: 'cancel_pending',
    ticket_store.RolesChanged: 'roles_changed',
    ticket_store.WrongAssigneeKind: 'agent_ticket',
    ticket_store.TaskChanged: 'ticket_changed',
    ticket_store.TaskOpen: 'not_closed',
    stages.GateOpen: 'gate_open',
    stages.StageRefused: 'stage_refused',
    ticket_store.InitiativeNotFound: 'initiative_not_found',
    ticket_store.InitiativeClosed: 'initiative_closed',
    ticket_store.FollowsParent: 'follows_parent',
    ticket_store.OtherInitiative: 'other_initiative',
}


@dataclasses.dataclass
class _Plan:
    """The field changes of an update, for ``TicketStore.set_fields``."""

    changes: dict[str, typing.Any]
    #: The roles that the checks read, or ``None`` when roles do not
    #: change.
    roles_read: dict[str, str] | None
    #: The roles of the ticket after the change.
    roles: dict[str, str]


async def _plan(
    db: graph.Graph,
    org_slug: str,
    task: dict[str, typing.Any],
    params: update_step.Params,
) -> _Plan:
    """Return the field changes of ``params``, checked as ``PATCH``
    checks them.

    Raises:
        422: ``invalid_labels``, ``invalid_roles``, ``role_not_member``,
            ``invalid_due_date``, or ``custom_fields_invalid``.

    """
    changes: dict[str, typing.Any] = {}
    if params.type is not None:
        changes['type'] = params.type
    labels: list[str] = list(task['labels'] or [])
    if params.labels_add or params.labels_remove:
        removed = set(normalize_labels(params.labels_remove))
        wanted = [
            label
            for label in normalize_labels(labels + params.labels_add)
            if label not in removed
        ]
        try:
            changes['labels'] = _LabelList.validate_python(wanted)
        except pydantic.ValidationError as e:
            raise _unprocessable('invalid_labels', str(e)) from e
        labels = changes['labels']
    known: dict[str, str] = dict(task['roles'] or {})
    roles = known
    roles_read: dict[str, str] | None = None
    if params.roles:
        try:
            sent = _RoleChanges.validate_python(params.roles)
        except pydantic.ValidationError as e:
            raise _unprocessable('invalid_roles', str(e)) from e
        people = {r: e for r, e in sent.items() if e is not None}
        try:
            await ticket_routes.role_members(db, org_slug, people, known)
        except fastapi.HTTPException as e:
            raise _unprocessable('role_not_member', str(e.detail)) from e
        # None clears a role.
        roles = {r: e for r, e in {**known, **sent}.items() if e is not None}
        changes['roles'] = roles
        roles_read = ticket_rows.effective_roles(task)
    if params.due_date is not None:
        try:
            changes['due_date'] = (
                datetime.date.fromisoformat(params.due_date)
                if params.due_date
                else None
            )
        except ValueError as e:
            raise _unprocessable(
                'invalid_due_date', f'{params.due_date!r} is not a date'
            ) from e
    values: dict[str, typing.Any] = dict(params.custom_fields)
    current = stages.current(task) or ''
    if params.stage is not None and (
        not params.stage_from or current in params.stage_from
    ):
        values[STAGE_FIELD] = params.stage
    if values:
        matches = await custom_fields.matched(
            db,
            params.type or task['type'],
            task['priority'],
            labels,
            custom_fields.initiative_key(task),
        )
        changes['custom_fields'] = custom_fields.validate(
            matches,
            values,
            partial=True,
            process=ticket_rows.in_process(task),
        )
    return _Plan(changes, roles_read, roles)


async def _person(
    db: graph.Graph, org_slug: str, email: str
) -> ticket_store.HandOff:
    try:
        return await ticket_routes.person_assignee(db, org_slug, email)
    except fastapi.HTTPException as e:
        raise _unprocessable(
            'assignee_not_member', f'{email!r} is not in the organization'
        ) from e


async def _agent(
    db: graph.Graph, org_slug: str, owner: str, agent_id: str
) -> ticket_store.HandOff:
    """Return an agent as the assignee of a ticket of ``owner``. As for
    a person, the owner must be able to make tickets."""
    if not await ticket_routes.may_create(db, org_slug, owner):
        raise _conflict(
            'owner_forbidden', f'{owner!r} cannot make agent tickets'
        )
    try:
        return await ticket_routes.agent_assignee(
            db, org_slug, agent_id, by_id=True
        )
    except fastapi.HTTPException as e:
        if e.status_code == http.HTTPStatus.CONFLICT:
            raise _conflict('agent_disabled', str(e.detail)) from e
        raise _unprocessable('agent_not_found', str(e.detail)) from e


async def _login_person(
    db: graph.Graph, org_slug: str, login: str
) -> ticket_store.HandOff | None:
    """Return the member of the org with the GitHub ``login``, or
    ``None``: a login of nobody, or of a person who left the org."""
    email = await pr_endpoints.person_for_login(db, org_slug, login)
    if not email:
        return None
    try:
        return await ticket_routes.person_assignee(db, org_slug, email)
    except fastapi.HTTPException:
        return None


@dataclasses.dataclass(frozen=True)
class _Target:
    to: ticket_store.HandOff
    #: The hand-off read roles of the ticket to choose the target, also
    #: when no role had a person: the target holds only while the
    #: roles do.
    from_role: bool
    #: The update changes a role that chose the target, or any role
    #: that the hand-off read when none had a person, so the target
    #: holds only once the field write commits.
    roles_changed: bool = False
    #: The owner that chose the target, as ``fallback_owner`` or as
    #: the owner that may make agent tickets for ``agent_id``: the
    #: target holds only while the ticket has this owner.
    owner: str | None = None


async def _target(
    db: graph.Graph,
    org_slug: str,
    task: dict[str, typing.Any],
    roles: dict[str, str],
    spec: update_step.HandOff,
) -> _Target | None:
    """Return who gets the ticket, or ``None`` when nobody matches.
    ``roles`` are the roles of the ticket after the update."""
    keys = [normalize_label(role) for role in spec.roles]
    read: dict[str, str] = task['roles'] or {}
    effective = ticket_rows.effective_roles({**task, 'roles': roles})
    to: ticket_store.HandOff | None = None
    # The roles up to the first one with a person: a later role does
    # not choose the target.
    inspected: list[str] = []
    for key in keys:
        inspected.append(key)
        if email := effective.get(key):
            to = await _person(db, org_slug, email)
            break
    if to is None and spec.email:
        to = await _person(db, org_slug, spec.email)
    if to is None and spec.github_login:
        to = await _login_person(db, org_slug, spec.github_login)
    owner: str | None = None
    if to is None and spec.agent_id:
        if task['assignee_kind'] == 'agent':
            raise _conflict(
                'agent_ticket',
                f'{task["short_id"]} is an agent ticket; hand it to a person',
            )
        owner = str(task['owner'])
        to = await _agent(db, org_slug, owner, spec.agent_id)
    if to is None and spec.fallback_owner:
        owner = str(task['owner'])
        # The service account of an agent cannot hold a person ticket.
        to = (
            await _person(db, org_slug, owner)
            if owners.is_person(owner)
            else ticket_store.HandOff('person')
        )
    if to is None and spec.fallback_unassigned:
        to = ticket_store.HandOff('person')
    if to is None:
        return None
    return _Target(
        dataclasses.replace(to, note=spec.note, notify=spec.notify),
        from_role=bool(keys),
        roles_changed=any(read.get(k) != roles.get(k) for k in inspected),
        owner=owner,
    )


def _same_assignee(
    task: dict[str, typing.Any], to: ticket_store.HandOff
) -> bool:
    if to.assignee_kind != task['assignee_kind']:
        return False
    if to.assignee_kind == 'person':
        return (to.assignee or '').lower() == (task['assignee'] or '').lower()
    return bool(to.agent_id == task['agent_id'])


async def _keep(
    db: graph.Graph, org_slug: str, task: dict[str, typing.Any]
) -> ticket_store.HandOff:
    """Return the assignee of a closed ticket, for a reopen that keeps
    it: an agent at the version that it has now."""
    if task['assignee_kind'] == 'agent':
        return await _agent(db, org_slug, task['owner'], task['agent_id'])
    return ticket_store.HandOff('person', assignee=task['assignee'])


@dataclasses.dataclass(frozen=True)
class Caller:
    """The organization of a step, and the actor of its writes."""

    db: graph.Graph
    tasks: ticket_store.TicketStore
    org_id: str
    org_slug: str
    actor: ticket_store.Actor


class _Refused(Exception):
    """A ticket write refused the change."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclasses.dataclass
class _Progress:
    """The writes of one update, in order."""

    task: dict[str, typing.Any]
    #: A write of this update committed.
    changed: bool = False
    #: The target of the hand-off has the ticket.
    handed_off: bool = False
    #: The ticket refused the status of the update.
    status_refused: bool = False


def _stale_check(
    task: dict[str, typing.Any], plan: _Plan, stage_from: list[str]
) -> abc.Callable[[dict[str, typing.Any]], bool]:
    """Return the check of the locked row for :meth:`set_fields`.

    ``task`` is the row that the plan read, also after a reopen: the
    labels that the plan read are still there. A custom-field change
    also needs the type and the priority, which select the blueprints
    that checked it, and a stage move a stage that ``stage_from``
    allows."""
    labels = list(task['labels'] or [])
    fields: dict[str, typing.Any] = plan.changes.get('custom_fields') or {}
    staged = STAGE_FIELD in fields

    def check(row: dict[str, typing.Any]) -> bool:
        if ('labels' in plan.changes or fields) and list(
            row['labels'] or []
        ) != labels:
            return False
        if (
            staged
            and stage_from
            and (stages.current(row) or '') not in stage_from
        ):
            return False
        return not fields or (row['type'], row['priority']) == (
            task['type'],
            task['priority'],
        )

    return check


async def _apply(
    caller: Caller,
    params: update_step.Params,
    plan: _Plan,
    target: _Target | None,
    progress: _Progress,
    *,
    reason: str,
    comment_key: str,
) -> None:
    """Make the writes of :func:`update`, and record them in
    ``progress``."""
    tasks, org_id, actor = caller.tasks, caller.org_id, caller.actor
    short_id: str = progress.task['short_id']
    # A role target gets the ticket only while the role holds them:
    # the roles as read before the field write, and as it left them.
    from_role = target is not None and target.from_role
    # The checks compare the locked rows with the row that the plan
    # read, not with a row that a reopen returned.
    planned = progress.task
    # A reopen gives the ticket to the target, unless the target comes
    # from a role change that has not committed yet: then a person
    # ticket reopens to its person, and the hand-off after the field
    # write gives it to the target. An agent ticket still goes to the
    # target in the reopen: kept, it would be queued for a runner.
    early = (
        target
        if target is not None
        and not (target.roles_changed and planned['assignee_kind'] == 'person')
        else None
    )
    reopened_to_target = False
    if params.reopen and progress.task['status'] == 'closed':
        progress.task = await tasks.reopen(
            org_id,
            short_id,
            reason,
            actor,
            early.to
            if early
            else await _keep(caller.db, caller.org_slug, planned),
            roles_read=(
                ticket_rows.effective_roles(planned) if from_role else None
            ),
            check=_all(
                _reopen_check(planned, early),
                _owner_check(early)
                if early is not None
                else _kept_owner_check(planned),
            ),
        )
        progress.changed = True
        reopened_to_target = early is not None
        progress.handed_off = reopened_to_target
    # ``changed`` comes from each locked write, not from the rows read
    # before it.
    if plan.changes:
        try:
            progress.task, wrote = await tasks.set_fields_changed(
                org_id,
                short_id,
                plan.changes,
                actor,
                roles_read=plan.roles_read,
                check=_stale_check(planned, plan, params.stage_from),
            )
        except stages.StageRefused as e:
            raise _Refused('stage_refused', str(e)) from e
        progress.changed |= wrote
    if params.initiative is not None:
        progress.task, wrote = await tasks.join_initiative(
            org_id,
            short_id,
            params.initiative.upper(),
            actor,
            # The join can set the stage, so it needs the guard too.
            check=lambda row: not _stage_refused(row, params),
        )
        progress.changed |= wrote
    key = params.comment_key or comment_key
    if params.comment and not await tasks.has_comment(
        progress.task['id'], key
    ):
        progress.task, wrote = await tasks.reply_changed(
            org_id, short_id, params.comment, actor, comment_key=key
        )
        progress.changed |= wrote
    if target is None or reopened_to_target:
        # The reopen gave the ticket to the target under its checks.
        # Another write could undo a change of assignee made since.
        return
    roles_read = (
        ticket_rows.effective_roles({**planned, 'roles': plan.roles})
        if from_role
        else None
    )
    if target.to.assignee_kind == 'agent' and _same_assignee(
        progress.task, target.to
    ):
        # The store refuses a hand-off of an agent ticket to an agent,
        # so check under the lock that the ticket is open and still has
        # the target, the owner and the roles that chose it: a write
        # since the row above could have given it back to a person. On
        # a failed check the hand-off below runs, and refuses a changed
        # owner with ``ticket_changed``.
        try:
            progress.task, _ = await tasks.set_fields_changed(
                org_id,
                short_id,
                {},
                actor,
                roles_read=roles_read,
                check=_all(
                    lambda row: _same_assignee(row, target.to),
                    _owner_check(target),
                ),
            )
        except ticket_store.TaskChanged:
            pass
        else:
            progress.handed_off = True
            return
    # A person target goes through the store also when it has the
    # ticket: the role and the assignee are checked under the lock, and
    # a hand-off to the assignee writes only the note that tells them
    # (see :meth:`hand_off_changed`). A closed ticket goes
    # through it too, so that the store refuses it with
    # ``ticket_closed``. ``changed`` comes from the locked row, not the
    # row read before it.
    progress.task, wrote = await tasks.hand_off_changed(
        org_id,
        short_id,
        target.to,
        actor,
        roles_read=roles_read,
        check=_owner_check(target),
    )
    progress.changed |= wrote
    progress.handed_off = True


#: The refusals of a status change that do not fail the step.
_STATUS_REFUSALS = (
    ticket_store.WrongAssigneeKind,
    ticket_store.TaskClosed,
    ticket_store.TransitionInvalid,
)


async def _set_status(
    caller: Caller, params: update_step.Params, progress: _Progress
) -> None:
    """Set the status of a person ticket, after the other writes of the
    update, so it wins over the ``open`` of a hand-off to a person. It
    goes through the write that people use, so a change starts the
    ``ticket_state_changed`` runs. An agent ticket, a closed ticket, or
    a move that the status does not allow sets ``status_refused`` and
    leaves the other changes standing. The current status changes
    nothing."""
    if params.status is None:
        return
    try:
        progress.task, changed = await caller.tasks.set_person_status_changed(
            caller.org_id,
            progress.task['short_id'],
            params.status,
            caller.actor,
        )
    except _STATUS_REFUSALS:
        progress.status_refused = True
        return
    progress.changed |= changed


def _assignee_check(
    task: dict[str, typing.Any],
) -> abc.Callable[[dict[str, typing.Any]], bool]:
    """Return a check that the locked row has the assignee of ``task``."""
    keys = ('assignee_kind', 'assignee', 'agent_id')
    read = tuple(task[k] for k in keys)
    return lambda row: tuple(row[k] for k in keys) == read


def _owner_check(
    target: _Target | None,
) -> abc.Callable[[dict[str, typing.Any]], bool] | None:
    """Return a check that the locked row has the owner that chose
    ``target``, or ``None`` when no owner chose it."""
    if target is None or target.owner is None:
        return None
    owner = target.owner
    return lambda row: bool(row['owner'] == owner)


def _kept_owner_check(
    task: dict[str, typing.Any],
) -> abc.Callable[[dict[str, typing.Any]], bool] | None:
    """Return a check that the locked row has the owner of ``task``
    when a reopen keeps its agent, which :func:`_keep` checked against
    that owner, or ``None`` for a person ticket."""
    if task['assignee_kind'] != 'agent':
        return None
    owner = task['owner']
    return lambda row: bool(row['owner'] == owner)


def _all(
    *checks: abc.Callable[[dict[str, typing.Any]], bool] | None,
) -> abc.Callable[[dict[str, typing.Any]], bool] | None:
    """Return a check that passes when each of ``checks`` passes."""
    found = [check for check in checks if check is not None]
    if not found:
        return None
    return lambda row: all(check(row) for check in found)


def _reopen_check(
    task: dict[str, typing.Any], target: _Target | None
) -> abc.Callable[[dict[str, typing.Any]], bool] | None:
    """Return the check of the locked row for a reopen.

    A reopen that keeps the assignee keeps the one that ``task`` has,
    not a newer one. Only a person ticket goes to an agent, as in a
    hand-off; a reopen to a person takes any assignee."""
    if target is None:
        return _assignee_check(task)
    if target.to.assignee_kind == 'agent':
        return lambda row: bool(row['assignee_kind'] == 'person')
    return None


def _output(
    progress: _Progress,
    params: update_step.Params,
    target: _Target | None,
    error: str | None = None,
) -> dict[str, typing.Any]:
    task = progress.task
    return update_step.Output(
        task_id=task['short_id'],
        stage=stages.current(task),
        status=task['status'],
        custom_fields=task.get('custom_fields') or {},
        assignee=task['assignee'],
        assignee_kind=task['assignee_kind'],
        roles=ticket_rows.effective_roles(task),
        labels=list(task['labels'] or []),
        initiative=custom_fields.initiative_key(task),
        changed=progress.changed,
        handed_off=None if params.hand_off is None else progress.handed_off,
        status_refused=progress.status_refused,
        error=error,
    ).model_dump(mode='json')


async def update(
    caller: Caller,
    params: update_step.Params,
    *,
    reason: str,
    comment_key: str,
) -> dict[str, typing.Any]:
    """Apply an ``update_ticket`` step and return its output.

    The changes are made in this order, each in its own write: a
    reopen, the fields, the initiative, the comment, the hand-off, the
    status (see :func:`_set_status`). A reopen with a
    hand-off gives the ticket to the new assignee in the reopen, except
    on a person ticket whose hand-off reads a role that the same update
    changes: that reopen keeps the assignee, and the hand-off is its
    own write after the fields. A hand-off to the owner
    (``fallback_owner``), or to an agent (``agent_id``, or the agent
    that a reopen keeps), holds only while the ticket has the owner
    that chose it.
    ``reason`` is the reason of a reopen. ``comment_key`` is the key of
    a comment when ``params`` gives none.

    A write that is refused after an earlier write of the step
    committed is not an error here: the output has its code in
    ``error``, so the result is kept with the idempotency key and a
    repeat does not make the earlier changes again.

    Raises:
        409: The ticket cannot change now (see :data:`_WRITE_ERRORS`),
            ``owner_forbidden``, ``agent_disabled``, or a reopen that is
            refused (``chain_pinned``, ``triggers_pending``,
            ``not_closed``).
        422: ``ticket_not_found``, ``assignee_not_member``,
            ``agent_not_found``, or a change that is not valid (see
            :func:`_plan`).

    """
    task = await caller.tasks.get(caller.org_id, params.ticket.upper())
    if task is None:
        raise not_found(params.ticket)
    if _stage_refused(task, params):
        # The guard holds for the whole step: a ticket in another stage
        # gets no comment, hand-off, reopen, or field change, and the
        # changes it would have made are not checked.
        output = _output(_Progress(task), params, None)
        output.update(handed_off=None, stage_refused=True)
        return output
    plan = await _plan(caller.db, caller.org_slug, task, params)
    target = (
        await _target(
            caller.db, caller.org_slug, task, plan.roles, params.hand_off
        )
        if params.hand_off is not None
        else None
    )
    progress = _Progress(task)
    try:
        try:
            await _apply(
                caller,
                params,
                plan,
                target,
                progress,
                reason=reason,
                comment_key=comment_key,
            )
            await _set_status(caller, params, progress)
        except ticket_store.TaskNotFound as e:
            raise _Refused('ticket_not_found', str(e)) from e
        except ticket_store.ReopenRefused as e:
            raise _Refused(e.reason, str(e)) from e
        except tuple(_WRITE_ERRORS) as e:
            raise _Refused(_WRITE_ERRORS[type(e)], str(e)) from e
    except _Refused as e:
        if progress.changed:
            return _output(progress, params, target, e.code)
        if e.code == 'stage_refused':
            # The process of the ticket does not permit the stage.
            output = _output(progress, params, None)
            output.update(handed_off=None, stage_refused=True)
            return output
        if e.code == 'ticket_not_found':
            raise not_found(params.ticket) from e
        raise _conflict(e.code, str(e)) from e
    return _output(progress, params, target)


def _stage_refused(
    task: dict[str, typing.Any], params: update_step.Params
) -> bool:
    """``stage_from`` does not allow the current stage of ``task``.
    It guards the whole step, also one that sets no stage."""
    return (
        bool(params.stage_from)
        and (stages.current(task) or '') not in params.stage_from
    )


def default_comment_key(run_id: uuid.UUID, node_key: str) -> str:
    """The comment key of a step that gives none: one per step of a
    run, so a repeat of the step does not comment twice."""
    return f'{run_id}:{node_key}'


# --- create_ticket ------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class NewTicket:
    """Where the ticket of a ``create_ticket`` step comes from."""

    #: The origin of the run, with the ``created_by_*`` keys of the
    #: step (see :func:`ticket_rows.created_by_workflow`).
    origin: ticket_routes.TaskOrigin
    #: The idempotency key of the ticket.
    key: str
    #: The owner when the step names none: a person, or the service
    #: account of the agent of the ticket. ``None`` when the person who
    #: activated the workflow can no longer make tickets.
    default_owner: str | None
    #: The id of the workflow of the run.
    workflow_id: str


async def _created(
    db: graph.Graph, task: dict[str, typing.Any]
) -> dict[str, typing.Any]:
    attributes = await workflow_tickets.attributes(db, task)
    return create_step.Output.model_validate(
        {
            **attributes,
            'task_id': task['short_id'],
            'status': task['status'],
            'description': task['description'],
            'owner': task['owner'],
            'assignee_kind': task['assignee_kind'],
            'assignee': task['assignee'],
            'stage': stages.current(task),
        }
    ).model_dump(mode='json')


def _key_conflict(key: str) -> fastapi.HTTPException:
    return _conflict(
        'task_key_conflict',
        f'Another ticket has the idempotency key {key!r}',
    )


async def _checked(
    db: graph.Graph,
    org_slug: str,
    params: create_step.Params,
    owner: str,
) -> ticket_routes.AgentTaskCreate:
    """Return the ticket of ``params``, checked as the create route
    checks it, with an error code for each refusal.

    Raises:
        409: ``owner_forbidden``, ``agent_disabled``.
        422: ``owner_not_member``, ``assignee_not_member``,
            ``agent_not_found``, ``invalid_due_date``,
            ``invalid_params``, ``role_not_member``, or
            ``project_not_found``.

    """
    # The default owner can be the service account of the agent, which
    # ``_agent`` checks. An owner that the step names is a person.
    if params.owner or owners.is_person(owner):
        try:
            await ticket_routes.person_assignee(db, org_slug, owner)
        except fastapi.HTTPException as e:
            raise _unprocessable(
                'owner_not_member', f'{owner!r} is not in the organization'
            ) from e
    slug: str | None = None
    assignee: str | None = None
    if params.agent_id:
        await _agent(db, org_slug, owner, params.agent_id)
        slug = await ticket_routes.agent_slug(db, org_slug, params.agent_id)
    elif not params.unassigned:
        assignee = params.assignee or owner
        await _person(db, org_slug, assignee)
    due_date: datetime.date | None = None
    if params.due_date:
        try:
            due_date = datetime.date.fromisoformat(params.due_date)
        except ValueError as e:
            raise _unprocessable(
                'invalid_due_date', f'{params.due_date!r} is not a date'
            ) from e
    try:
        data = ticket_routes.AgentTaskCreate(
            assignee_kind='agent' if slug else 'person',
            agent_slug=slug,
            assignee=assignee,
            title=params.title,
            description=params.description,
            project_ids=[params.project] if params.project else [],
            initiative=params.initiative,
            priority=params.priority,
            type=params.type,
            due_date=due_date,
            labels=params.labels,
            roles=params.roles,
            custom_fields=params.custom_fields,
            requires=[
                ticket_routes.TicketRequirement(
                    short_id=r.ticket, gates=r.gates
                )
                for r in params.requires
            ],
        )
    except pydantic.ValidationError as e:
        raise _unprocessable('invalid_params', str(e)) from e
    try:
        await ticket_routes.role_members(db, org_slug, data.roles)
    except fastapi.HTTPException as e:
        raise _unprocessable('role_not_member', str(e.detail)) from e
    try:
        await ticket_routes.project_slugs(db, org_slug, data.project_ids)
    except fastapi.HTTPException as e:
        raise _unprocessable('project_not_found', str(e.detail)) from e
    return data


async def _prerequisites(
    caller: Caller, data: ticket_routes.AgentTaskCreate
) -> None:
    """Refuse a prerequisite that is not a ticket of the org.

    Raises:
        422: ``prerequisite_not_found``.

    """
    for r in data.requires:
        if await caller.tasks.get(caller.org_id, r.short_id.upper()) is None:
            raise _unprocessable(
                'prerequisite_not_found',
                f'The organization has no ticket {r.short_id!r}',
            )


async def create(
    caller: Caller, params: create_step.Params, new: NewTicket
) -> dict[str, typing.Any]:
    """Make the ticket of a ``create_ticket`` step and return the
    output of the step.

    A ticket with the key that a ``create_ticket`` step of the same
    workflow made is returned as it is, so a retry, or a run that
    repeats a custom key, makes no second ticket. The key is unique
    per run origin (kind and id), as for every ticket: a run of another
    origin, such as another deployment or another ticket of a
    ``ticket_state_changed`` trigger, makes its own ticket with it. The
    ticket has the origin of the run, so it is not the work of the
    step: the run does not cancel it when it ends.

    Raises:
        403: ``owner_forbidden``: the person who activated the workflow
            can no longer make tickets.
        409: ``task_key_conflict``: a ticket with the key that the
            workflow did not make. ``owner_forbidden``: the owner of an
            agent ticket cannot make agent tickets. ``agent_disabled``.
            ``initiative_closed``.
        422: See :func:`_checked`, ``prerequisite_not_found``,
            ``team_not_found``, ``initiative_not_found``, or
            ``custom_fields_invalid`` (the Ticket blueprints, as the
            create route checks them).

    """
    found = await caller.tasks.find_by_idempotency_key(
        caller.org_id, new.origin.kind, new.origin.id, new.key
    )
    if found is None:
        if new.default_owner is None:
            raise fastapi.HTTPException(
                status_code=403, detail={'error': 'owner_forbidden'}
            )
        owner = params.owner or new.default_owner
        data = await _checked(caller.db, caller.org_slug, params, owner)
        await _prerequisites(caller, data)
        try:
            found, _ = await ticket_routes.make_task(
                caller.db,
                caller.tasks,
                caller.org_slug,
                caller.org_id,
                data,
                new.origin,
                new.key,
                owner,
                caller.actor,
            )
        except fastapi.HTTPException as e:
            if e.status_code == http.HTTPStatus.CONFLICT and not (
                # It has its own code: ``initiative_closed``.
                isinstance(e.detail, dict)
            ):
                # The agent was disabled after the check.
                raise _conflict('agent_disabled', str(e.detail)) from e
            raise
    if ticket_rows.created_by_workflow(found) != new.workflow_id:
        raise _key_conflict(new.key)
    return await _created(caller.db, found)
