"""The To do list of the caller: the tickets that wait on them.

Each ticket asks for one action (``stage`` in the API), the first that
applies:

- ``answer``: a ticket that the caller owns has an open request. The
  clock starts when the oldest open request opened.
- ``review``: the ticket is ``needs_review`` and the caller is its
  person assignee, or owns it and no person is assigned. The clock
  starts at the last change to ``needs_review`` in the event log (the
  last update when the log has no such event).
- ``verify`` / ``merge``: a person ticket that the caller handed to
  another person with a ``return_step`` came back to them (the other
  person closed it as done). The clock starts when it came back. The
  target is the ``review`` target.
- ``ship``: a pull request linked to the ticket is merged and its
  project has not deployed to a terminal environment since, by the rule
  of ``GET …/pull-requests/pending-deploy``. The clock starts at the
  oldest such merge.
- ``held``: a held ticket that the caller owns has a gating prerequisite
  that closed with an outcome that does not release it. The clock starts
  at the last such close.
- ``go_no_go``: the ticket is ``open`` or ``queued``, not ranked, and
  not parked (no ``parked`` label). The clock starts when the ticket was
  created or given to the caller, whichever is later.

Park and unpark are label changes (``PATCH …/tickets/{short_id}`` with
``labels``): a parked ticket stays in the backlog, but it no longer asks
for a go / no-go decision.

Other tickets (ranked, in progress, running) do not wait on the caller
and are left out. Tickets are ordered by the design rule: ``(urgent ?
1e6 : 0) + hours waited / target x (dependents ? 2 : 1)``, most first.
The level of the initiative of a ticket changes its target (PRD D11).
``held`` has no target and follows the other actions, oldest first.

The proposals of the PM agent that wait for the decision of the caller
are in a list of their own, oldest first (ADR 0040). Each has a score on
the same scale as a ticket, with the ``answer`` target, so a client can
mix the two lists.
"""

from __future__ import annotations

import asyncio
import datetime
import typing

import fastapi
import pydantic

from imbi.api import pm_notices, pm_proposals, teams, tickets
from imbi.api.auth import organizations, permissions
from imbi.api.endpoints import initiatives as initiatives_api
from imbi.api.endpoints import projects, pull_requests
from imbi.api.endpoints import tickets as tickets_api
from imbi.api.tickets import custom_fields, stages
from imbi.api.tickets import store as ticket_store
from imbi.common import clickhouse, graph, models

ticket_todo_router = fastapi.APIRouter(tags=['Agent Tasks'])

Stage = typing.Literal[
    'answer', 'review', 'verify', 'merge', 'ship', 'go_no_go', 'held'
]

#: The label of a parked ticket: it leaves Go / no-go.
PARKED_LABEL = 'parked'

#: The score of an urgent ticket, above any late one.
_URGENT = 1e6


class TodoProject(pydantic.BaseModel):
    id: str
    slug: str


class TodoPullRequest(pydantic.BaseModel):
    """A pull request linked to the ticket, as ClickHouse has it.

    ``state`` is ``unknown`` when the PR is not synced. ``unshipped``:
    merged, and not deployed to a terminal environment since.
    ``release_version``: the tag of the first release of its project
    made after the merge (see :func:`_release_index`); ``None`` until
    there is one.
    """

    url: str
    number: int | None = None
    state: typing.Literal['open', 'closed', 'merged', 'unknown']
    created_at: datetime.datetime | None = None
    merged_at: datetime.datetime | None = None
    unshipped: bool = False
    project_id: str | None = None
    release_version: str | None = None


class TodoEnvironment(pydantic.BaseModel):
    """The release that one environment of the project runs."""

    slug: str
    name: str
    tag: str | None = None
    committish: str | None = None
    deployed_at: datetime.datetime
    #: The environment runs the release of each merged PR of the
    #: ticket, or a later one.
    has_change: bool = False


class TodoHandoff(pydantic.BaseModel):
    """The newest event that gave the ticket to the caller.

    ``by`` is the actor: an email for a person (``human``), the service
    account (``imbi-workflows`` for a workflow) for ``system``, or the
    agent id. ``note`` is ``None`` when the hand-off had none.
    """

    note: str | None = None
    by: str | None = None
    by_kind: str | None = None
    at: datetime.datetime | None = None


class TodoTicket(pydantic.BaseModel):
    short_id: str
    title: str
    status: str
    priority: str
    assignee_kind: str
    assignee: str | None = None
    owner: str
    stage: Stage
    #: When the stage clock started.
    since: datetime.datetime
    waited_hours: float
    #: The target of the action, changed by the level of the initiative.
    #: ``None`` for ``held``.
    target_hours: float | None = None
    #: The sort key; ``None`` for ``held``.
    score: float | None = None
    #: Open tickets that depend on this one.
    dependents: int
    #: The oldest open request, for ``answer``.
    request_id: str | None = None
    request_title: str | None = None
    #: ``verify`` or ``merge`` while the ticket waits to return to its
    #: owner, and after it returned.
    return_step: str | None = None
    progress_note: str | None = None
    #: The key of the initiative.
    initiative: str | None = None
    #: The stage of the ticket in the process of its initiative.
    process_stage: str | None = None
    #: See the ticket.
    skipped_gates: list[str] | None = None
    projects: list[TodoProject]
    pull_requests: list[TodoPullRequest]
    #: The releases of the project by environment, in pipeline order;
    #: empty unless the ticket has exactly one project.
    track: list[TodoEnvironment]
    #: The values of the summary fields of the ticket, in blueprint
    #: order; only the fields that have a value.
    summary_fields: list[custom_fields.SummaryField] = []
    #: Why the ticket is with the caller; ``None`` when no event gave
    #: it to them.
    handoff: TodoHandoff | None = None


class TodoTargets(models.ActionTargets):
    #: ``None`` for a caller without ``initiative:read``.
    by_level: models.TargetFactors | None = pydantic.Field(
        default_factory=models.TargetFactors
    )


class TodoProposal(initiatives_api.InitiativeProposal):
    """A proposal of the PM agent that the caller decides."""

    #: The key of the initiative.
    initiative: str
    initiative_name: str
    #: The action of the row, as for a ticket.
    stage: typing.Literal['decide'] = 'decide'
    waited_hours: float
    #: The ``answer`` target, changed by the level of the initiative.
    target_hours: float
    #: The sort key, comparable with the ``score`` of a ticket.
    score: float


class TodoResponse(pydantic.BaseModel):
    targets: TodoTargets
    tickets: list[TodoTicket]
    #: Empty for a caller without ``initiative:read``.
    proposals: list[TodoProposal] = []


class WorkNextInitiative(pydantic.BaseModel):
    key: str
    name: str
    level: models.InitiativeLevel


class WorkNextTicket(pydantic.BaseModel):
    short_id: str
    title: str
    priority: str
    #: ``None``: no one has the ticket, and the caller can take it.
    assignee: str | None = None
    owner: str
    initiative: WorkNextInitiative | None = None


class WorkNextResponse(pydantic.BaseModel):
    """``ticket`` is ``None`` when the caller can start no ticket."""

    ticket: WorkNextTicket | None = None


_ORG_QUERY: typing.LiteralString = """
MATCH (o:Organization {{id: {org_id}}})
OPTIONAL MATCH (e:Environment)-[:BELONGS_TO]->(o)
RETURN o.stage_targets AS targets,
       collect({{slug: e.slug, name: e.name,
                 sort_order: coalesce(e.sort_order, 0),
                 terminal: coalesce(e.terminal, false)}}) AS envs
"""


async def _org_settings(
    db: graph.Graph, org_id: str
) -> tuple[models.StageTargets, list[dict[str, typing.Any]]]:
    """The stage targets and the environments (by sort order)."""
    rows = await db.execute(
        _ORG_QUERY, {'org_id': org_id}, ['targets', 'envs']
    )
    if not rows:
        return models.StageTargets(), []
    targets = models.StageTargets.model_validate(
        graph.parse_agtype(rows[0]['targets']) or {}
    )
    raw = typing.cast(
        'list[dict[str, typing.Any]]',
        graph.parse_agtype(rows[0]['envs']) or [],
    )
    envs = sorted(
        (e for e in raw if e.get('slug')),
        key=lambda e: (e['sort_order'], e['slug']),
    )
    return targets, envs


async def _pull_requests(
    db: graph.Graph,
    org_slug: str,
    urls: list[str],
    envs: list[dict[str, typing.Any]],
) -> dict[str, TodoPullRequest]:
    """The synced state of each PR url, with ``unshipped`` set.

    ``envs`` are the environments of the organization, from
    :func:`_org_settings`. Only the PRs of the projects of the
    organization count: a link to the PR of another organization is
    ``unknown``, like a PR that is not synced.
    """
    found = {url: TodoPullRequest(url=url, state='unknown') for url in urls}
    fetch_projects = pull_requests._fetch_org_projects
    org_projects = list(await fetch_projects(db, org_slug)) if urls else []
    if not org_projects:
        return found
    rows = await clickhouse.query(
        'SELECT url, project_id, pr_number, state, merged,'
        ' created_at, merged_at FROM pull_requests FINAL'
        ' WHERE url IN {urls:Array(String)}'
        ' AND project_id IN (SELECT project_id FROM project_ids)',
        {'urls': urls},
        project_ids=org_projects,
    )
    merged_projects: set[str] = set()
    for row in rows:
        merged = bool(row['merged'])
        if merged:
            merged_projects.add(str(row['project_id']))
        found[str(row['url'])] = TodoPullRequest(
            url=str(row['url']),
            project_id=str(row['project_id']),
            number=int(row['pr_number']),
            state='merged' if merged else row['state'],
            created_at=clickhouse.as_utc_or_none(row['created_at']),
            merged_at=clickhouse.as_utc_or_none(row['merged_at']),
        )
    if not merged_projects:
        return found
    deployed = await pull_requests._last_terminal_deploys(
        db,
        sorted(merged_projects),
        pull_requests.terminal_environment_slugs(envs),
    )
    # A merge is unshipped when its project's last terminal deploy
    # started at or before it. A project with no such deploy has none.
    last_deployed = {
        project_id: datetime.datetime.fromisoformat(started_at).replace(
            tzinfo=datetime.UTC
        )
        for project_id, started_at, _ in deployed
    }
    for pr in found.values():
        at = last_deployed.get(pr.project_id or '')
        if pr.state == 'merged' and pr.merged_at and at and at <= pr.merged_at:
            pr.unshipped = True
    return found


_RELEASES: typing.LiteralString = """
MATCH (p:Project)-[:OWNED_BY]->(:Team)
      -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
WHERE p.id IN {ids}
MATCH (p)-[:HAS_RELEASE]->(r:Release)
WHERE r.tag IS NOT NULL
RETURN p.id AS project_id, r.tag AS tag, r.created_at AS created_at
"""

_TIMESTAMP = pydantic.TypeAdapter(datetime.datetime)

#: A project's tagged releases, oldest first: (created_at, tag).
type Releases = list[tuple[datetime.datetime, str]]


async def _releases(
    db: graph.Graph, org_slug: str, project_ids: list[str]
) -> dict[str, Releases]:
    """The tagged releases of each project of the org, oldest first."""
    if not project_ids:
        return {}
    rows = await db.execute(
        _RELEASES,
        {'org_slug': org_slug, 'ids': project_ids},
        ['project_id', 'tag', 'created_at'],
    )
    out: dict[str, Releases] = {}
    for row in rows:
        created = graph.parse_agtype(row['created_at'])
        if not created:
            continue
        out.setdefault(str(graph.parse_agtype(row['project_id'])), []).append(
            (
                _TIMESTAMP.validate_python(created),
                str(graph.parse_agtype(row['tag'])),
            )
        )
    for releases in out.values():
        releases.sort()
    return out


def _release_index(
    releases: Releases, merged_at: datetime.datetime
) -> int | None:
    """The index of the release that shipped a merge: the first one made
    at or after ``merged_at``; ``None`` when none is.

    ponytail: time rule, assumes releases are cut from the default
    branch head. Wrong for a release cut from an older commit after the
    merge (a hotfix or a re-tag) and for a PR merged into another
    branch. Upgrade: map the merge_commit_sha of PRs to releases with
    one GitHub compare per release (F7 option 2).
    """
    return next(
        (i for i, (at, _) in enumerate(releases) if at >= merged_at), None
    )


def _classify(
    row: dict[str, typing.Any], prs: list[TodoPullRequest], email: str
) -> tuple[Stage, datetime.datetime] | None:
    """The stage of a ticket and when its clock started; ``None`` when
    it does not wait on the caller."""
    if row['answer_since'] is not None:
        return 'answer', row['answer_since']
    if (
        row['origin_kind'] == ticket_store.PM_ORIGIN
        and row['status'] in ('open', 'queued')
        and (row['assignee'] or '').lower() == email.lower()
    ):
        # The PM agent gave it to this person: its question, or work
        # that waits on them until they start it (PRD I3).
        return 'answer', row['assigned_since']
    reviewer = (
        row['assignee'] if row['assignee_kind'] == 'person' else None
    ) or row['owner']
    if row['review_since'] is not None and reviewer.lower() == email.lower():
        return 'review', row['review_since']
    if row['return_step'] and row['assignee'] == row['owner']:
        return row['return_step'], row['assigned_since']
    merges = [p.merged_at for p in prs if p.unshipped and p.merged_at]
    if merges:
        return 'ship', min(merges)
    if row['held_since'] is not None:
        return 'held', row['held_since']
    if (
        row['status'] in ('open', 'queued')
        and row['backlog_rank'] is None
        # The plan of the initiative is the decision (PRD D7).
        and row['initiative_id'] is None
        and PARKED_LABEL not in row['labels']
    ):
        return 'go_no_go', row['assigned_since']
    return None


def _waits_on_other(row: dict[str, typing.Any], email: str) -> bool:
    """Whether the ticket waits for the decision of another person, or of
    a role that nobody has, in the process of its initiative (ADR 0039).
    Its owner cannot decide."""
    return bool(
        row['status'] == 'needs_review'
        and (row['assignee'] or '').lower() != email.lower()
        and tickets.in_process(row)
    )


def _needed_release(indexes: list[int | None]) -> int | None:
    """The release index that an environment needs for every merged PR
    of a ticket: the latest one. ``None`` when there is no merged PR,
    or one has no release yet."""
    if not indexes or None in indexes:
        return None
    return max(typing.cast(list[int], indexes))


def _order(ticket: TodoTicket) -> tuple[int, float, datetime.datetime]:
    """Scored tickets by score, most first; then ``held``, oldest
    first."""
    if ticket.score is None:
        return 1, 0.0, ticket.since
    return 0, -ticket.score, ticket.since


async def _proposals(
    db: graph.Graph, org_id: str, auth: permissions.AuthContext
) -> list[dict[str, typing.Any]]:
    """The proposals that wait for the caller: they are the person to
    ask, and they can decide."""
    if auth.user is None or not tickets_api.holds(auth, 'initiative:read'):
        return []
    email = auth.user.email.lower()
    return [
        row
        for row in await pm_proposals.pending(db, org_id)
        if pm_notices.decider(row['initiative']).lower() == email
        and initiatives_api.refused_decider(auth, row['initiative']) is None
    ]


def _timing(
    since: datetime.datetime,
    target: float | None,
    level: str | None,
    targets: models.StageTargets,
    now: datetime.datetime,
) -> tuple[float, float | None]:
    """The hours waited, and ``target`` changed by the initiative level."""
    waited = max((now - since).total_seconds() / 3600, 0.0)
    if target is not None and level:
        target *= getattr(targets.by_level, level)
    return waited, target


def _todo_proposal(
    row: dict[str, typing.Any],
    targets: models.StageTargets,
    now: datetime.datetime,
) -> TodoProposal:
    """A pending proposal, timed like an ``answer`` ticket."""
    initiative = row['initiative']
    waited, target = _timing(
        row['created_at'], targets.answer, initiative['level'], targets, now
    )
    return TodoProposal.model_validate(
        row
        | {
            'initiative': initiative['key'],
            'initiative_name': initiative['name'],
            'may_decide': True,
            'waited_hours': waited,
            'target_hours': target,
            'score': waited / typing.cast('float', target),
        }
    )


@ticket_todo_router.get('/todo', response_model=TodoResponse)
async def list_ticket_todo(
    org_slug: str,
    org_id: organizations.MemberOrgId,
    store: tickets.Store,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:read')),
    ],
) -> TodoResponse:
    """List the tickets that wait on the caller, in the order to do
    them, each in one To do stage (``answer``, ``review``, ``verify``,
    ``merge``, ``ship``, ``go_no_go``, or ``held``) with when its clock
    started, the open tickets that depend on it, its pull requests, and
    the releases of its project, and the values of its summary fields
    (``summary_fields``), and the newest hand-off that gave it to the
    caller, with its note, who made it and when (``handoff``; ``None``
    when none did). ``targets`` are the targets of the
    organization, in hours, with the factors of the initiative levels
    (``by_level``); ``target_hours`` of a ticket has its factor. A
    caller that is not a person has none. A caller without
    ``initiative:read`` gets no ``by_level``, and targets with no factor.
    ``proposals`` are the proposals of the PM agent that wait for the
    decision of the caller, oldest first.

    Raises:
        403: The caller is not a member of the org.

    """
    email = auth.user.email if auth.user is not None else ''
    show = tickets_api.holds(auth, 'initiative:read')
    (targets, envs), rows, summaries, proposals = await asyncio.gather(
        _org_settings(db, org_id),
        store.todo(org_id, email) if email else asyncio.sleep(0, []),
        custom_fields.summaries(db),
        _proposals(db, org_id, auth),
    )
    rows = [row for row in rows if not _waits_on_other(row, email)]
    urls = sorted({url for row in rows for url in row['pr_urls']})
    single = sorted(
        {
            str(row['projects'][0]['id'])
            for row in rows
            if len(row['projects']) == 1
        }
    )
    prs, releases = await asyncio.gather(
        _pull_requests(db, org_slug, urls, envs),
        projects._fetch_current_releases(db, single)
        if single
        else asyncio.sleep(
            0, projects.CurrentReleaseState(current={}, latest={})
        ),
    )
    # Releases count only for merged PRs: their own projects, and the
    # one project of a ticket that has a merged PR (its track).
    merged = {
        url
        for url, pr in prs.items()
        if pr.state == 'merged' and pr.merged_at and pr.project_id
    }
    tagged = await _releases(
        db,
        org_slug,
        sorted(
            {str(prs[url].project_id) for url in merged}
            | {
                str(row['projects'][0]['id'])
                for row in rows
                if len(row['projects']) == 1
                and merged.intersection(row['pr_urls'])
            }
        ),
    )
    # The release of each merged PR, by index in its project's list.
    shipped_in: dict[str, int | None] = {}
    for pr in prs.values():
        if pr.state == 'merged' and pr.merged_at and pr.project_id:
            index = _release_index(tagged.get(pr.project_id, []), pr.merged_at)
            shipped_in[pr.url] = index
            if index is not None:
                pr.release_version = tagged[pr.project_id][index][1]
    target_by_stage: dict[Stage, float | None] = {
        'answer': targets.answer,
        'review': targets.review,
        'verify': targets.review,
        'merge': targets.review,
        'ship': targets.ship,
        'go_no_go': targets.go_no_go,
        'held': None,
    }
    now = datetime.datetime.now(datetime.UTC)
    found: list[TodoTicket] = []
    for row in rows:
        linked = [prs[url] for url in row['pr_urls']]
        classified = _classify(row, linked, email)
        if classified is None:
            continue
        stage, since = classified
        initiative: dict[str, typing.Any] = row['initiative'] or {}
        waited, target = _timing(
            since,
            target_by_stage[stage],
            initiative.get('level') if show else None,
            targets,
            now,
        )
        score = None
        if target is not None:
            score = (_URGENT if row['priority'] == 'urgent' else 0) + (
                waited / target * (2 if row['dependents'] else 1)
            )
        ticket_projects = [TodoProject(**p) for p in row['projects']]
        current = (
            releases.current.get(ticket_projects[0].id, {})
            if len(ticket_projects) == 1
            else {}
        )
        # A release index counts in the list of the PR's own project,
        # so only the PRs of the track's project can compare to it.
        track_id = (
            str(ticket_projects[0].id) if len(ticket_projects) == 1 else None
        )
        needed = _needed_release(
            [
                shipped_in[p.url]
                for p in linked
                if p.url in shipped_in and str(p.project_id) == track_id
            ]
        )
        order = (
            {
                tag: i
                for i, (_, tag) in enumerate(
                    tagged.get(ticket_projects[0].id, [])
                )
            }
            if len(ticket_projects) == 1
            else {}
        )
        found.append(
            TodoTicket(
                short_id=row['short_id'],
                title=row['title'],
                status=row['status'],
                priority=row['priority'],
                assignee_kind=row['assignee_kind'],
                assignee=row['assignee'],
                owner=row['owner'],
                stage=stage,
                since=since,
                waited_hours=waited,
                target_hours=target,
                score=score,
                dependents=row['dependents'],
                request_id=str(row['request_id'])
                if row['request_id']
                else None,
                request_title=row['request_title'],
                return_step=row['return_step'],
                progress_note=row['progress_note'],
                initiative=initiative.get('key'),
                skipped_gates=row['skipped_gates'],
                process_stage=stages.current(row)
                if tickets.in_process(row)
                else None,
                projects=ticket_projects,
                pull_requests=linked,
                track=[
                    TodoEnvironment(
                        slug=env['slug'],
                        name=env['name'] or env['slug'],
                        tag=release.tag,
                        committish=release.committish,
                        deployed_at=release.deployed_at,
                        has_change=needed is not None
                        and order.get(release.tag or '', -1) >= needed,
                    )
                    for env in envs
                    if (release := current.get(env['slug'])) is not None
                ],
                summary_fields=summaries.of(row),
                handoff=TodoHandoff(
                    note=row['handoff_note'],
                    by=row['handoff_by'],
                    by_kind=row['handoff_actor_kind'],
                    at=row['handoff_at'],
                )
                if row['handoff_at'] is not None
                else None,
            )
        )
    found.sort(key=_order)
    shown = TodoTargets.model_validate(targets.model_dump())
    if not show:
        found = [tickets_api.hide_initiative(t) for t in found]
        shown.by_level = None
    return TodoResponse(
        targets=shown,
        tickets=found,
        proposals=[_todo_proposal(row, targets, now) for row in proposals],
    )


@ticket_todo_router.get('/next', response_model=WorkNextResponse)
async def get_work_next(
    org_id: organizations.MemberOrgId,
    store: tickets.Store,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('ticket:read')),
    ],
) -> WorkNextResponse:
    """The first ticket in the order of work that the caller can start:
    an open ticket that is assigned to them, or that has no assignee and
    is of one of their teams or of no team. Nothing is assigned; the
    caller decides to take it. A caller that is not a person has none.

    A ticket in no initiative counts only when it has a rank: else it
    waits on the go or no-go decision of its owner.

    Raises:
        403: The caller is not a member of the org.

    """
    if auth.user is None:
        return WorkNextResponse()
    email = auth.user.email
    row = await store.work_next(
        org_id,
        email,
        await teams.ids_of_member(db, org_id, email),
        PARKED_LABEL,
    )
    if row is None:
        return WorkNextResponse()
    if not tickets_api.holds(auth, 'initiative:read'):
        row = tickets_api.hide_initiative(row)
    return WorkNextResponse(ticket=WorkNextTicket.model_validate(row))
