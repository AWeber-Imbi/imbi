"""The To do list of the caller: the tickets that wait on them.

Each ticket is in one stage, the first that applies:

- ``answer``: a ticket that the caller owns has an open request. The
  clock starts when the oldest open request opened.
- ``review``: the ticket is ``needs_review``. The clock starts at the
  last change to ``needs_review`` in the event log (the last update when
  the log has no such event).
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
1e6 : 0) + hours waited / stage target x (dependents ? 2 : 1)``, most
first. ``held`` has no target and follows the other stages, oldest
first.
"""

from __future__ import annotations

import asyncio
import datetime
import typing

import fastapi
import pydantic

from imbi.api import tickets
from imbi.api.auth import organizations, permissions
from imbi.api.endpoints import projects, pull_requests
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
    """

    url: str
    number: int | None = None
    state: typing.Literal['open', 'closed', 'merged', 'unknown']
    created_at: datetime.datetime | None = None
    merged_at: datetime.datetime | None = None
    unshipped: bool = False


class TodoEnvironment(pydantic.BaseModel):
    """The release that one environment of the project runs."""

    slug: str
    name: str
    tag: str | None = None
    committish: str | None = None
    deployed_at: datetime.datetime


class TodoTicket(pydantic.BaseModel):
    short_id: str
    title: str
    status: str
    priority: str
    assignee_kind: str
    assignee: str | None = None
    stage: Stage
    #: When the stage clock started.
    since: datetime.datetime
    waited_hours: float
    #: ``None`` for ``held``.
    target_hours: int | None = None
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
    projects: list[TodoProject]
    pull_requests: list[TodoPullRequest]
    #: The releases of the project by environment, in pipeline order;
    #: empty unless the ticket has exactly one project.
    track: list[TodoEnvironment]


class TodoResponse(pydantic.BaseModel):
    targets: models.StageTargets
    tickets: list[TodoTicket]


_ORG_QUERY: typing.LiteralString = """
MATCH (o:Organization {{id: {org_id}}})
OPTIONAL MATCH (e:Environment)-[:BELONGS_TO]->(o)
RETURN o.stage_targets AS targets,
       collect({{slug: e.slug, name: e.name,
                 sort_order: coalesce(e.sort_order, 0)}}) AS envs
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
    db: graph.Graph, org_slug: str, urls: list[str]
) -> dict[str, TodoPullRequest]:
    """The synced state of each PR url, with ``unshipped`` set.

    Only the PRs of the projects of the organization count: a link to
    the PR of another organization is ``unknown``, like a PR that is
    not synced.
    """
    found = {url: TodoPullRequest(url=url, state='unknown') for url in urls}
    fetch_projects = pull_requests._fetch_org_projects  # pyright: ignore[reportPrivateUsage]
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
            number=int(row['pr_number']),
            state='merged' if merged else row['state'],
            created_at=_utc(row['created_at']),
            merged_at=_utc(row['merged_at']),
        )
    if not merged_projects:
        return found
    fetch_envs = pull_requests._fetch_terminal_environments  # pyright: ignore[reportPrivateUsage]
    envs = await fetch_envs(db, org_slug)
    deployed = await pull_requests._last_terminal_deploys(  # pyright: ignore[reportPrivateUsage]
        db, sorted(merged_projects), list(envs)
    )
    if not deployed:
        return found
    unshipped = await clickhouse.query(
        'SELECT pr.url AS url FROM pull_requests AS pr FINAL'
        ' INNER JOIN project_ids AS d ON d.project_id = pr.project_id'
        ' WHERE pr.url IN {urls:Array(String)}'
        ' AND pr.project_id IN (SELECT project_id FROM project_ids)'
        ' AND pr.merged AND d.last_deployed_at <= pr.merged_at',
        {'urls': urls},
        project_ids=deployed,
        columns=pull_requests._DEPLOYED_COLUMNS,  # pyright: ignore[reportPrivateUsage]
    )
    for row in unshipped:
        found[str(row['url'])].unshipped = True
    return found


def _utc(value: typing.Any) -> datetime.datetime | None:
    """A ClickHouse timestamp (naive UTC) as an aware one."""
    if not isinstance(value, datetime.datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=datetime.UTC)


def _classify(
    row: dict[str, typing.Any], prs: list[TodoPullRequest]
) -> tuple[Stage, datetime.datetime] | None:
    """The stage of a ticket and when its clock started; ``None`` when
    it does not wait on the caller."""
    if row['answer_since'] is not None:
        return 'answer', row['answer_since']
    if row['review_since'] is not None:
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
        and PARKED_LABEL not in row['labels']
    ):
        return 'go_no_go', row['assigned_since']
    return None


def _order(ticket: TodoTicket) -> tuple[int, float, datetime.datetime]:
    """Scored tickets by score, most first; then ``held``, oldest
    first."""
    if ticket.score is None:
        return 1, 0.0, ticket.since
    return 0, -ticket.score, ticket.since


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
    the releases of its project. ``targets`` are the stage targets of
    the organization, in hours. A caller that is not a person has none.

    Raises:
        403: The caller is not a member of the org.

    """
    (targets, envs), rows = await asyncio.gather(
        _org_settings(db, org_id),
        store.todo(org_id, auth.user.email)
        if auth.user is not None
        else asyncio.sleep(0, []),
    )
    urls = sorted({url for row in rows for url in row['pr_urls']})
    single = sorted(
        {
            str(row['projects'][0]['id'])
            for row in rows
            if len(row['projects']) == 1
        }
    )
    prs, releases = await asyncio.gather(
        _pull_requests(db, org_slug, urls),
        projects._fetch_current_releases(db, single)  # pyright: ignore[reportPrivateUsage]
        if single
        else asyncio.sleep(
            0, projects.CurrentReleaseState(current={}, latest={})
        ),
    )
    target_by_stage: dict[Stage, int | None] = {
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
        classified = _classify(row, linked)
        if classified is None:
            continue
        stage, since = classified
        waited = max((now - since).total_seconds() / 3600, 0.0)
        target = target_by_stage[stage]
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
        found.append(
            TodoTicket(
                short_id=row['short_id'],
                title=row['title'],
                status=row['status'],
                priority=row['priority'],
                assignee_kind=row['assignee_kind'],
                assignee=row['assignee'],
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
                projects=ticket_projects,
                pull_requests=linked,
                track=[
                    TodoEnvironment(
                        slug=env['slug'],
                        name=env['name'] or env['slug'],
                        tag=release.tag,
                        committish=release.committish,
                        deployed_at=release.deployed_at,
                    )
                    for env in envs
                    if (release := current.get(env['slug'])) is not None
                ],
            )
        )
    found.sort(key=_order)
    return TodoResponse(targets=targets, tickets=found)
