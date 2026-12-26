"""Pull request read endpoints (ClickHouse-backed, read-only).

Two routers are provided:

- ``pull_requests_project_router`` — mounted under
  ``/organizations/{org_slug}/projects/{project_id}/pull-requests``
  returns PRs for a single project.

- ``pull_requests_router`` — mounted under
  ``/organizations/{org_slug}/pull-requests``
  returns PRs across all projects in the org.  The org's project IDs
  are resolved from the graph first so the response is scoped correctly.
"""

from __future__ import annotations

import asyncio
import datetime
import http
import json
import logging
import typing

import fastapi
import httpx
import pydantic

from imbi.api import plugins
from imbi.api.auth import permissions
from imbi.api.identity import repository as identity_repository
from imbi.common import clickhouse, environments, graph
from imbi.common import deployments as deployment_nodes
from imbi.common.plugins import errors as plugin_errors

LOGGER = logging.getLogger(__name__)

pull_requests_router = fastapi.APIRouter(tags=['Pull Requests'])
pull_requests_project_router = fastapi.APIRouter(tags=['Pull Requests'])

DEFAULT_LIMIT: int = 50
MAX_LIMIT: int = 500

#: The ``author`` or ``reviewer`` value that means the GitHub login of
#: the caller.
ME = '@me'

#: The slug of the plugin of the GitHub identity connections. The
#: GitHub package has one plugin; a flavor (``github.com``, GHEC, GHES)
#: is an option of its Integration, not a plugin slug.
GITHUB_PLUGIN_SLUG = 'github'

_TIMESTAMP_FIELDS: frozenset[str] = frozenset(
    {
        'created_at',
        'updated_at',
        'merged_at',
        'last_deployed_at',
    }
)

ReviewerState = typing.Literal[
    'requested', 'approved', 'changes_requested', 'commented', 'dismissed'
]


class PullRequestReviewer(pydantic.BaseModel):
    """A requested or past reviewer on a pull request.

    ``state`` is ``requested`` while a review request is pending
    (including a re-request after an earlier review), otherwise the
    reviewer's latest approve / request-changes / dismissed review, or
    ``commented`` when they only left comments.  ``team`` marks a
    requested GitHub team, whose ``login`` is the team slug.
    """

    login: str
    state: ReviewerState
    team: bool = False
    submitted_at: datetime.datetime | None = None


class PullRequestResponse(pydantic.BaseModel):
    """A single pull request record from ClickHouse."""

    project_id: str
    pr_id: str
    pr_number: int
    title: str
    url: str
    state: str
    author: str
    draft: bool
    merged: bool
    created_at: datetime.datetime
    updated_at: datetime.datetime
    merged_at: datetime.datetime | None = None
    additions: int
    deletions: int
    changed_files: int
    reviewers: list[PullRequestReviewer] = pydantic.Field(default_factory=list)


class PullRequestListResponse(pydantic.BaseModel):
    data: list[PullRequestResponse]
    project_count: int
    total: int
    #: ``@me`` was asked for and the caller has no GitHub identity.
    github_identity_missing: bool = False


# Default look-back window on ``merged_at`` for the pending-deploy view.
# A project that stopped deploying through Imbi would otherwise pin
# every PR ever merged into it on the widget forever.
DEFAULT_PENDING_DEPLOY_DAYS: int = 90
MAX_PENDING_DEPLOY_DAYS: int = 365
PENDING_DEPLOY_LIMIT: int = 200


class PendingDeployPullRequest(pydantic.BaseModel):
    """A merged pull request not yet deployed to a terminal environment."""

    project_id: str
    project_name: str | None = None
    pr_id: str
    pr_number: int
    title: str
    url: str
    author: str
    merged_at: datetime.datetime
    additions: int
    deletions: int
    # Start of the project's most recent deploy to a terminal
    # environment; it predates ``merged_at`` by construction.
    last_deployed_at: datetime.datetime
    # Slug and name of the environment of that deploy.
    last_deployed_environment: str | None = None
    last_deployed_environment_name: str | None = None


class PendingDeployResponse(pydantic.BaseModel):
    """Merged-but-undeployed PRs, oldest merge first."""

    since: datetime.datetime
    # Slugs of the environments that count as "deployed": the last
    # environment of every promotion pipeline.
    environments: list[str]
    data: list[PendingDeployPullRequest]
    #: The number of matching PRs across every page.
    total: int = 0
    #: ``author=@me`` was asked for and the caller has no GitHub
    #: identity.
    github_identity_missing: bool = False


class PullRequestCounts(pydantic.BaseModel):
    """Open PRs and unshipped merges of one project or team."""

    open: int = 0
    unshipped: int = 0


class ProjectPullRequestCounts(PullRequestCounts):
    project_id: str


class TeamPullRequestCounts(PullRequestCounts):
    team_slug: str


class PullRequestCountsResponse(pydantic.BaseModel):
    """PR counts of the organization, by project and by team.

    Projects and teams with no open PR and no unshipped merge are left
    out.
    """

    # The terminal environments, as on ``pending-deploy``.
    environments: list[str]
    projects: list[ProjectPullRequestCounts]
    teams: list[TeamPullRequestCounts]


# Default look-back window for the activity report when ``since`` is absent.
DEFAULT_ACTIVITY_DAYS: int = 30


class PRActivityRow(pydantic.BaseModel):
    """Per-author PR activity counts with the resolved Imbi user.

    ``login`` is always the raw GitHub login from the PR record.  The
    user fields are populated only when the login resolves to an Imbi
    user via that user's GitHub ``IdentityConnection``.
    """

    login: str
    email: str | None = None
    display_name: str | None = None
    avatar_url: str | None = None
    created: int
    open: int
    closed: int
    merged: int


class PRActivityResponse(pydantic.BaseModel):
    """PR activity for the org, one row per GitHub author."""

    since: datetime.datetime
    members: int
    rows: list[PRActivityRow]


def _row_to_response(row: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """Attach UTC tzinfo to naive datetime columns from ClickHouse."""
    out: dict[str, typing.Any] = {}
    for k, v in row.items():
        if (
            k in _TIMESTAMP_FIELDS
            and isinstance(v, datetime.datetime)
            and v.tzinfo is None
        ):
            v = v.replace(tzinfo=datetime.UTC)
        out[k] = v
    return out


async def _fetch_org_projects(
    db: graph.Pool,
    org_slug: str,
) -> dict[str, str | None]:
    """Return the name of each project of the org that is not archived,
    by id.

    Org-wide PR views should not count PRs nobody will act on.
    """
    query: typing.LiteralString = """
    MATCH (p:Project)-[:OWNED_BY]->(:Team)
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    WHERE coalesce(p.archived, false) = false
    RETURN p.id AS id, p.name AS name
    """
    records = await db.execute(query, {'org_slug': org_slug}, ['id', 'name'])
    return {
        str(graph.parse_agtype(r['id'])): graph.parse_agtype(r.get('name'))
        for r in records
        if graph.parse_agtype(r['id'])
    }


async def github_login(
    db: graph.Graph, auth: permissions.AuthContext
) -> str | None:
    """Return the GitHub login of the caller, or ``None``.

    The login comes from the metadata of the active identity connection
    of the caller to a ``github`` Integration. The ``subject`` of that
    connection is the numeric GitHub user id, not the login, so
    :meth:`permissions.AuthContext.identity_for` cannot supply it.
    """
    if auth.user is None:
        return None
    for row in await identity_repository.list_for_user(db, auth.user.id):
        if row.get('plugin') != GITHUB_PLUGIN_SLUG:
            continue
        login = row['metadata'].get('login')
        if row.get('status') == 'active' and login:
            return str(login)
    return None


async def _resolve_me(
    db: graph.Graph, auth: permissions.AuthContext, *values: str | None
) -> tuple[list[str | None], bool]:
    """Replace each ``@me`` in ``values`` with the login of the caller.

    Returns the values and ``True`` when ``@me`` is used and the caller
    has no GitHub login.
    """
    if ME not in values:
        return list(values), False
    login = await github_login(db, auth)
    return [login if v == ME else v for v in values], login is None


def _check_pagination(limit: int, offset: int) -> None:
    """Raise 400 when ``limit`` or ``offset`` is out of range."""
    if limit < 1 or limit > MAX_LIMIT:
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'limit must be 1..{MAX_LIMIT}',
        )
    if offset < 0:
        raise fastapi.HTTPException(
            status_code=400,
            detail='offset must be >= 0',
        )


async def _list_prs(
    *,
    project_ids: list[str],
    state: str | None = None,
    author: str | None = None,
    reviewer: str | None = None,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
    include_drafts: bool = False,
) -> PullRequestListResponse:
    """Run the ClickHouse query and return a paginated response.

    Draft PRs are excluded unless ``include_drafts`` is set.
    """
    _check_pagination(limit, offset)
    if not project_ids:
        return PullRequestListResponse(data=[], project_count=0, total=0)

    clauses: list[str] = ['project_id IN (SELECT project_id FROM project_ids)']
    params: dict[str, typing.Any] = {}

    if state is not None:
        clauses.append('state = {state:String}')
        params['state'] = state

    if author is not None:
        clauses.append('author = {author:String}')
        params['author'] = author

    if reviewer is not None:
        # A pending review request only matters on an open PR.
        clauses.append(
            "state = 'open' AND pr_id IN (SELECT pr_id"
            ' FROM pull_request_review_requests FINAL'
            ' WHERE project_id IN (SELECT project_id FROM project_ids)'
            ' AND has(requested_reviewers, {reviewer:String}))'
        )
        params['reviewer'] = reviewer

    if not include_drafts:
        clauses.append('NOT draft')

    where = ' AND '.join(clauses)
    count_sql = (
        'SELECT count() AS total,'  # noqa: S608
        ' count(DISTINCT project_id) AS project_count'
        ' FROM pull_requests FINAL WHERE ' + where
    )
    params['limit'] = limit
    params['offset'] = offset
    data_sql = (
        'SELECT * FROM pull_requests FINAL WHERE '  # noqa: S608
        + where
        + ' ORDER BY created_at DESC, pr_id DESC'
        + ' LIMIT {limit:UInt32} OFFSET {offset:UInt32}'
    )

    count_rows = await clickhouse.query(
        count_sql, params, project_ids=project_ids
    )
    total = int(count_rows[0]['total']) if count_rows else 0
    project_count = int(count_rows[0]['project_count']) if count_rows else 0

    data_rows = await clickhouse.query(
        data_sql, params, project_ids=project_ids
    )
    data = [
        PullRequestResponse.model_validate(_row_to_response(r))
        for r in data_rows
    ]
    # Only open PRs have reviewers worth showing; closed and merged
    # listings skip the extra queries.
    if state == 'open':
        await _attach_reviewers(project_ids, data)
    return PullRequestListResponse(
        data=data,
        project_count=project_count,
        total=total,
    )


async def _attach_reviewers(
    project_ids: list[str], prs: list[PullRequestResponse]
) -> None:
    """Fill in ``reviewers`` on each PR, best-effort.

    Reviewers are extra detail on a listing that works without them,
    so a ClickHouse failure here is logged and the PRs go back with no
    reviewers rather than failing the request.
    """
    pr_ids = [pr.pr_id for pr in prs]
    if not pr_ids:
        return
    try:
        reviews = await _fetch_reviews(project_ids, pr_ids)
        requests = await _fetch_review_requests(project_ids, pr_ids)
    except Exception:
        LOGGER.exception('Failed to load pull request reviewers')
        return
    for pr in prs:
        users, teams = requests.get(pr.pr_id, ([], []))
        pr.reviewers = _merge_reviewers(
            author=pr.author,
            requested=users,
            teams=teams,
            reviews=reviews.get(pr.pr_id, []),
        )


async def _fetch_review_requests(
    project_ids: list[str], pr_ids: list[str]
) -> dict[str, tuple[list[str], list[str]]]:
    """Pending ``(users, teams)`` review requests by ``pr_id``."""
    sql = (
        'SELECT pr_id, requested_reviewers, requested_teams'
        ' FROM pull_request_review_requests FINAL'
        ' WHERE project_id IN (SELECT project_id FROM project_ids)'
        ' AND pr_id IN {pr_ids:Array(String)}'
    )
    rows = await clickhouse.query(
        sql, {'pr_ids': pr_ids}, project_ids=project_ids
    )
    return {
        str(row['pr_id']): (
            _strings(row.get('requested_reviewers')),
            _strings(row.get('requested_teams')),
        )
        for row in rows
    }


def _strings(value: object) -> list[str]:
    """A ClickHouse ``Array(String)`` value as ``list[str]``."""
    if not isinstance(value, list | tuple):
        return []
    return [str(v) for v in typing.cast('list[object]', value)]


async def _fetch_reviews(
    project_ids: list[str], pr_ids: list[str]
) -> dict[str, list[dict[str, typing.Any]]]:
    """Each reviewer's latest review state, grouped by ``pr_id``.

    A reviewer's state is their latest non-comment review (approved,
    changes requested, or dismissed); a reviewer who only commented is
    ``commented``.  That matches how GitHub decides a reviewer's
    verdict: a comment after an approval does not undo the approval.
    """
    # Aliases avoid the column names: ClickHouse would otherwise resolve
    # ``state`` inside the aggregates to the aggregate itself.
    sql = (
        'SELECT pr_id, reviewer,'
        " if(countIf(state != 'commented') > 0,"
        " argMaxIf(state, submitted_at, state != 'commented'),"
        " 'commented') AS review_state,"
        ' max(submitted_at) AS last_submitted_at'
        ' FROM pull_request_reviews FINAL'
        ' WHERE project_id IN (SELECT project_id FROM project_ids)'
        ' AND pr_id IN {pr_ids:Array(String)}'
        ' GROUP BY pr_id, reviewer'
        ' ORDER BY last_submitted_at ASC'
    )
    rows = await clickhouse.query(
        sql, {'pr_ids': pr_ids}, project_ids=project_ids
    )
    out: dict[str, list[dict[str, typing.Any]]] = {}
    for row in rows:
        out.setdefault(str(row['pr_id']), []).append(row)
    return out


def _merge_reviewers(
    *,
    author: str,
    requested: list[str],
    teams: list[str],
    reviews: list[dict[str, typing.Any]],
) -> list[PullRequestReviewer]:
    """Combine pending requests and past reviews into one list.

    The author's own reviews (replies to comments show up as
    ``commented`` reviews) are left out.  A pending request wins over an
    earlier review: GitHub removes a reviewer from the request list
    when they submit, so a reviewer still on it was asked again.
    """
    by_login: dict[str, PullRequestReviewer] = {}
    for row in reviews:
        login = str(row.get('reviewer') or '')
        if not login or login == author:
            continue
        submitted = row.get('last_submitted_at')
        if (
            isinstance(submitted, datetime.datetime)
            and submitted.tzinfo is None
        ):
            submitted = submitted.replace(tzinfo=datetime.UTC)
        by_login[login] = PullRequestReviewer(
            login=login,
            state=row.get('review_state') or 'commented',
            submitted_at=submitted,
        )
    for login in requested:
        if login and login != author:
            by_login[login] = PullRequestReviewer(
                login=login, state='requested'
            )
    out = list(by_login.values())
    out.extend(
        PullRequestReviewer(login=slug, state='requested', team=True)
        for slug in teams
        if slug
    )
    return out


@pull_requests_project_router.get(
    '/',
    response_model=PullRequestListResponse,
)
async def list_project_pull_requests(
    project_id: str,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:read'),
        ),
    ],
    state: str | None = None,
    author: str | None = None,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
) -> PullRequestListResponse:
    """List pull requests for a single project.

    Optional ``state`` filter accepts ``open`` or ``closed``.
    Optional ``author`` filter accepts a GitHub login.
    Results are ordered newest first.  Drafts are included and archived
    projects are allowed: the project page filters drafts itself and
    stays readable after the project is archived. The router
    dependency checks that the project is in the organization.
    """
    return await _list_prs(
        project_ids=[project_id],
        state=state,
        author=author,
        limit=limit,
        offset=offset,
        include_drafts=True,
    )


@pull_requests_router.get(
    '/',
    response_model=PullRequestListResponse,
)
async def list_org_pull_requests(
    org_slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:read'),
        ),
    ],
    state: str | None = None,
    author: str | None = None,
    reviewer: str | None = None,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
) -> PullRequestListResponse:
    """List pull requests across all projects in the organization.

    The set of projects is resolved from the graph so results are
    scoped to the calling user's org.  Optional ``state`` filter
    accepts ``open`` or ``closed``.  Optional ``author`` filter
    accepts a GitHub login.  Optional ``reviewer`` filter accepts a
    GitHub login and keeps the open PRs with a pending review request
    for that login.  ``author`` and ``reviewer`` also accept ``@me``,
    the GitHub login of the caller; when the caller has none, the list
    is empty and ``github_identity_missing`` is true.  Results are
    ordered newest first.
    """
    (author, reviewer), missing = await _resolve_me(db, auth, author, reviewer)
    if missing:
        _check_pagination(limit, offset)
        return PullRequestListResponse(
            data=[], project_count=0, total=0, github_identity_missing=True
        )
    project_ids = list(await _fetch_org_projects(db, org_slug))
    return await _list_prs(
        project_ids=project_ids,
        state=state,
        author=author,
        reviewer=reviewer,
        limit=limit,
        offset=offset,
    )


def terminal_environment_slugs(
    envs: list[dict[str, typing.Any]],
) -> list[str]:
    """Slugs of the environment that ends each promotion pipeline.

    A pipeline ends at an environment flagged ``terminal`` or, when no
    flag is set, at the highest ``sort_order``; either way the last
    environment of each chain from :func:`environments.split_chains`
    is where a merged PR counts as deployed.
    """
    slugs: list[str] = []
    for chain in environments.split_chains(envs):
        slug = chain[-1].get('slug')
        if slug and slug not in slugs:
            slugs.append(str(slug))
    return slugs


async def _fetch_terminal_environments(
    db: graph.Pool, org_slug: str
) -> dict[str, str]:
    """Resolve the terminal environments of the organization, slug to
    name."""
    query: typing.LiteralString = """
    MATCH (e:Environment)-[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
    RETURN e.slug AS slug,
           coalesce(e.sort_order, 0) AS sort_order,
           coalesce(e.terminal, false) AS terminal,
           e.name AS name
    """
    records = await db.execute(
        query,
        {'org_slug': org_slug},
        ['slug', 'sort_order', 'terminal', 'name'],
    )
    envs = [
        {key: graph.parse_agtype(record[key]) for key in record}
        for record in records
    ]
    names = {str(e['slug']): str(e['name'] or e['slug']) for e in envs}
    return {slug: names[slug] for slug in terminal_environment_slugs(envs)}


async def _last_terminal_deploys(
    db: graph.Pool,
    project_ids: list[str],
    environment_slugs: list[str],
    active_since: datetime.datetime | None = None,
) -> list[tuple[str, str, str]]:
    """When each project last started a deploy to a terminal environment,
    read from the ``Deployment`` nodes through the state stored on each
    project.

    Returns ``(project_id, started_at, environment_slug)`` rows for the
    ``project_ids`` external table, ``started_at`` as UTC text.
    Projects with no terminal deploy are left out, and so are projects
    whose last one started before ``active_since`` when it is given.
    """
    if not environment_slugs:
        return []
    states = await deployment_nodes.current_and_latest_from_state(
        db, project_ids
    )
    # Oldest first, so the newest attempt of each project is kept.
    latest = {
        s.project_id: s.latest
        for s in sorted(
            (
                s
                for s in states
                if s.environment.get('slug') in environment_slugs
            ),
            key=lambda s: deployment_nodes.started_at(s.latest),
        )
    }
    return [
        (
            project_id,
            deployment_nodes.started_at(deployment).strftime(
                '%Y-%m-%d %H:%M:%S.%f'
            )[:-3],
            str(deployment.environment['slug']),
        )
        for project_id, deployment in latest.items()
        if active_since is None
        or deployment_nodes.started_at(deployment) >= active_since
    ]


#: Columns of the ``project_ids`` external table that
#: :func:`_last_terminal_deploys` fills.
_DEPLOYED_COLUMNS: typing.Final = (
    'project_id String',
    "last_deployed_at DateTime64(3, 'UTC')",
    'last_deployed_environment String',
)


async def _list_pending_deploy(
    *,
    deployed: list[tuple[str, str, str]],
    author: str | None,
    since: datetime.datetime,
    bots: bool = False,
    limit: int = PENDING_DEPLOY_LIMIT,
    offset: int = 0,
) -> tuple[list[PendingDeployPullRequest], int]:
    """Merged PRs whose project has not deployed to a terminal env since.

    ``deployed`` holds the rows of :func:`_last_terminal_deploys`.  A
    deploy that started before the merge cannot contain it, whichever
    way it finished.  Projects with no terminal deploy (a library, say)
    never appear -- there is nothing to deploy them to.

    ``bots`` keeps only PRs opened by GitHub Apps and bot accounts,
    which GitHub names with a ``[bot]`` suffix (``dependabot[bot]``).

    Returns one page of rows and the number of rows on all pages.
    """
    if not deployed:
        return [], 0
    params: dict[str, typing.Any] = {
        'since': since,
        'limit': limit,
        'offset': offset,
    }
    author_clause = ''
    if author is not None:
        author_clause = ' AND pr.author = {author:String}'
        params['author'] = author
    if bots:
        # GitHub names Apps and bot accounts with a trailing ``[bot]``;
        # anchor the suffix so ``user[bot]archive`` is not a bot.
        author_clause += " AND pr.author LIKE '%[bot]'"
    body = (
        ' FROM pull_requests AS pr FINAL'  # noqa: S608
        ' INNER JOIN project_ids AS d ON d.project_id = pr.project_id'
        ' WHERE pr.project_id IN (SELECT project_id FROM project_ids)'
        ' AND pr.merged AND NOT pr.draft'
        ' AND pr.merged_at >= {since:DateTime64(3)}'
        ' AND d.last_deployed_at <= pr.merged_at' + author_clause
    )
    sql = (
        'SELECT pr.project_id AS project_id, pr.pr_id AS pr_id,'
        ' pr.pr_number AS pr_number, pr.title AS title, pr.url AS url,'
        ' pr.author AS author, pr.merged_at AS merged_at,'
        ' pr.additions AS additions, pr.deletions AS deletions,'
        ' d.last_deployed_at AS last_deployed_at,'
        ' d.last_deployed_environment AS last_deployed_environment'
        + body
        + ' ORDER BY pr.merged_at ASC, pr.pr_id ASC'
        ' LIMIT {limit:UInt32} OFFSET {offset:UInt32}'
    )
    count_rows, rows = await asyncio.gather(
        *(
            clickhouse.query(
                query, params, project_ids=deployed, columns=_DEPLOYED_COLUMNS
            )
            for query in ('SELECT count() AS total' + body, sql)
        )
    )
    total = int(count_rows[0]['total']) if count_rows else 0
    return [
        PendingDeployPullRequest.model_validate(_row_to_response(row))
        for row in rows
    ], total


@pull_requests_router.get(
    '/pending-deploy', response_model=PendingDeployResponse
)
async def list_pending_deploy_pull_requests(
    org_slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:read'),
        ),
    ],
    author: str | None = None,
    days: int = DEFAULT_PENDING_DEPLOY_DAYS,
    bots: bool = False,
    include_stale: bool = False,
    limit: int = PENDING_DEPLOY_LIMIT,
    offset: int = 0,
) -> PendingDeployResponse:
    """List merged PRs not yet deployed to a terminal environment.

    A PR is pending while its project's latest deploy to the last
    environment of a promotion pipeline (production, typically)
    started at or before the merge.  Only PRs merged in the last
    ``days`` days are considered; ``author`` narrows to one GitHub
    login (``@me``: the login of the caller; when the caller has none,
    the list is empty and ``github_identity_missing`` is true) and
    ``bots`` to authors named with GitHub's ``[bot]`` suffix.
    Projects whose last terminal deploy started before the ``days``
    window no longer deploy through Imbi, so their merges would stay
    pending until they age out; they are left out unless
    ``include_stale`` is true.  Rows are
    ordered oldest merge first and paged with ``limit`` and ``offset``;
    ``total`` is the number of rows on all pages.
    """
    _check_pagination(limit, offset)
    if days < 1 or days > MAX_PENDING_DEPLOY_DAYS:
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'days must be 1..{MAX_PENDING_DEPLOY_DAYS}',
        )
    since = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=days)
    (author,), missing = await _resolve_me(db, auth, author)
    if missing:
        return PendingDeployResponse(
            since=since,
            environments=[],
            data=[],
            github_identity_missing=True,
        )
    projects, envs = await asyncio.gather(
        _fetch_org_projects(db, org_slug),
        _fetch_terminal_environments(db, org_slug),
    )
    slugs = list(envs)
    data, total = await _list_pending_deploy(
        deployed=await _last_terminal_deploys(
            db, list(projects), slugs, None if include_stale else since
        ),
        author=author,
        since=since,
        bots=bots,
        limit=limit,
        offset=offset,
    )
    for row in data:
        row.project_name = projects.get(row.project_id)
        if row.last_deployed_environment:
            row.last_deployed_environment_name = envs.get(
                row.last_deployed_environment
            )
    return PendingDeployResponse(
        since=since, environments=slugs, data=data, total=total
    )


async def _fetch_project_teams(
    db: graph.Pool, org_slug: str
) -> dict[str, str]:
    """Map each project of the org that is not archived to its team
    slug."""
    query: typing.LiteralString = """
    MATCH (p:Project)-[:OWNED_BY]->(t:Team)
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    WHERE coalesce(p.archived, false) = false
    RETURN p.id AS id, t.slug AS team
    """
    records = await db.execute(query, {'org_slug': org_slug}, ['id', 'team'])
    return {
        str(graph.parse_agtype(r['id'])): str(graph.parse_agtype(r['team']))
        for r in records
    }


@pull_requests_router.get('/counts', response_model=PullRequestCountsResponse)
async def get_pull_request_counts(
    org_slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:read'),
        ),
    ],
) -> PullRequestCountsResponse:
    """Count the open PRs and the unshipped merges of the organization,
    by project and by team. Drafts and archived projects are left out.

    An unshipped merge is a merged PR that is not yet deployed to a
    terminal environment, by the rule of ``pending-deploy``, but with
    no ``days`` window and with the stale projects included.
    """
    teams, envs = await asyncio.gather(
        _fetch_project_teams(db, org_slug),
        _fetch_terminal_environments(db, org_slug),
    )
    open_rows, deployed = await asyncio.gather(
        clickhouse.query(
            'SELECT project_id, count() AS c FROM pull_requests FINAL'
            ' WHERE project_id IN (SELECT project_id FROM project_ids)'
            " AND state = 'open' AND NOT draft"
            ' GROUP BY project_id',
            {},
            project_ids=list(teams),
        )
        if teams
        else _no_rows(),
        _last_terminal_deploys(db, list(teams), list(envs)),
    )
    unshipped_rows = (
        await clickhouse.query(
            'SELECT pr.project_id AS project_id, count() AS c'
            ' FROM pull_requests AS pr FINAL'
            ' INNER JOIN project_ids AS d ON d.project_id = pr.project_id'
            ' WHERE pr.project_id IN (SELECT project_id FROM project_ids)'
            ' AND pr.merged AND NOT pr.draft'
            ' AND d.last_deployed_at <= pr.merged_at'
            ' GROUP BY pr.project_id',
            {},
            project_ids=deployed,
            columns=_DEPLOYED_COLUMNS,
        )
        if deployed
        else []
    )
    projects: dict[str, ProjectPullRequestCounts] = {}
    for field, rows in (('open', open_rows), ('unshipped', unshipped_rows)):
        for row in rows:
            pid = str(row['project_id'])
            counts = projects.setdefault(
                pid, ProjectPullRequestCounts(project_id=pid)
            )
            setattr(counts, field, int(row['c']))
    by_team: dict[str, TeamPullRequestCounts] = {}
    for counts in projects.values():
        slug = teams[counts.project_id]
        team = by_team.setdefault(slug, TeamPullRequestCounts(team_slug=slug))
        team.open += counts.open
        team.unshipped += counts.unshipped
    return PullRequestCountsResponse(
        environments=list(envs),
        projects=list(projects.values()),
        teams=list(by_team.values()),
    )


async def _no_rows() -> list[dict[str, typing.Any]]:
    return []


def _parse_since(value: str | None) -> datetime.datetime:
    """Parse the ``since`` query param (inclusive lower bound, UTC).

    Accepts a ``YYYY-MM-DD`` date or a full ISO timestamp; defaults to
    ``DEFAULT_ACTIVITY_DAYS`` ago at midnight UTC when absent.
    """
    if not value:
        start = datetime.datetime.now(datetime.UTC) - datetime.timedelta(
            days=DEFAULT_ACTIVITY_DAYS
        )
        return start.replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        day = datetime.date.fromisoformat(value)
    except ValueError:
        pass
    else:
        return datetime.datetime.combine(
            day, datetime.time.min, tzinfo=datetime.UTC
        )
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        raise fastapi.HTTPException(
            status_code=400,
            detail='since must be an ISO date (YYYY-MM-DD) or timestamp',
        ) from None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=datetime.UTC)
    return parsed.astimezone(datetime.UTC)


def _login_from_metadata(raw: typing.Any) -> str | None:
    """Extract the GitHub ``login`` from an IdentityConnection metadata.

    ``metadata`` is stored as a JSON-encoded string literal by the graph
    client, so decode the agtype, then JSON-decode a string payload.
    """
    parsed = graph.parse_agtype(raw)
    if isinstance(parsed, str):
        try:
            parsed = json.loads(parsed)
        except json.JSONDecodeError, TypeError:
            return None
    if isinstance(parsed, dict):
        login = typing.cast('dict[str, typing.Any]', parsed).get('login')
        return str(login) if login else None
    return None


async def _fetch_login_users(
    db: graph.Pool,
    org_slug: str,
) -> dict[str, dict[str, str | None]]:
    """Map lower-cased GitHub login -> Imbi user display fields.

    Built from every active ``IdentityConnection`` whose bound
    ``Integration`` belongs to ``org_slug``, runs the ``github`` plugin,
    and whose metadata carries a ``login``. A connection to another
    organization's integration does not name a user here (#1044).
    Plugin Architecture v3: an ``IdentityConnection`` keys off
    ``Integration.id`` (``c.integration_id``) rather than a
    ``USES_PLUGIN`` edge to a ``:Plugin`` node, so the Integration is
    joined by property equality. Restricting to the ``github`` plugin
    prevents a non-GitHub connection sharing the same metadata key from
    mapping a PR author to the wrong Imbi user.  Logins without a GitHub
    connection simply won't appear.
    """
    query: typing.LiteralString = """
    MATCH (u:User)-[:HAS_IDENTITY]->(c:IdentityConnection)
    WHERE c.status = 'active'
    MATCH (i:Integration)-[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
    WHERE i.id = c.integration_id AND i.plugin = 'github'
    RETURN u.email AS email,
           u.display_name AS display_name,
           u.avatar_url AS avatar_url,
           c.metadata AS metadata
    """
    records = await db.execute(
        query,
        {'org_slug': org_slug},
        ['email', 'display_name', 'avatar_url', 'metadata'],
    )
    out: dict[str, dict[str, str | None]] = {}
    for row in records:
        login = _login_from_metadata(row.get('metadata'))
        if not login:
            continue
        avatar = graph.parse_agtype(row.get('avatar_url'))
        out[login.lower()] = {
            'email': graph.parse_agtype(row['email']),
            'display_name': graph.parse_agtype(row['display_name']),
            'avatar_url': str(avatar) if avatar else None,
        }
    return out


async def person_for_login(
    db: graph.Pool, org_slug: str, login: str
) -> str | None:
    """Return the email of the person whose active GitHub identity in
    ``org_slug`` has ``login`` (see :func:`_fetch_login_users`), or
    ``None``."""
    found = (await _fetch_login_users(db, org_slug)).get(login.lower())
    email = found['email'] if found else None
    return str(email) if email else None


async def _fetch_pr_activity(
    project_ids: list[str],
    since: datetime.datetime,
) -> list[dict[str, typing.Any]]:
    """Aggregate created/open/closed/merged counts per author.

    Every column covers the PRs created on/after ``since``: ``open``,
    ``closed`` (closed without merging) and ``merged`` are the current
    state of that same set, so ``created == open + closed + merged`` on
    every row.  A PR opened before ``since`` is not counted anywhere,
    even if it merged in-window; anchoring ``merged`` on ``merged_at``
    instead made the columns disagree with ``created``.  Draft PRs are
    excluded from every count.
    """
    if not project_ids:
        return []
    # Alias the aggregates to non-column names: aliasing ``AS merged``
    # would shadow the ``merged`` column, and ClickHouse then resolves
    # ``merged`` in WHERE to the aggregate (ILLEGAL_AGGREGATION).
    sql = (
        'SELECT author,'
        ' countIf(created_at >= {since:DateTime64(3)}) AS created_count,'
        " countIf(state = 'open' AND created_at >= {since:DateTime64(3)})"
        ' AS open_count,'
        " countIf(state != 'open' AND NOT merged"
        ' AND created_at >= {since:DateTime64(3)}) AS closed_count,'
        ' countIf(merged AND created_at >= {since:DateTime64(3)})'
        ' AS merged_count'
        ' FROM pull_requests FINAL'
        ' WHERE project_id IN (SELECT project_id FROM project_ids)'
        ' AND NOT draft'
        ' AND created_at >= {since:DateTime64(3)}'
        ' GROUP BY author'
    )
    return await clickhouse.query(
        sql, {'since': since}, project_ids=project_ids
    )


@pull_requests_router.get('/activity', response_model=PRActivityResponse)
async def pull_request_activity(
    org_slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:read'),
        ),
    ],
    since: str | None = None,
) -> PRActivityResponse:
    """Per-member PR activity (created/open/closed/merged) for the org.

    ``since`` is an inclusive lower bound (``YYYY-MM-DD`` or ISO
    timestamp); it defaults to 30 days ago.  Authors are resolved to
    Imbi users via their GitHub identity connections where possible;
    unresolved logins are returned as-is.  Rows are ordered by merged
    then created, descending.
    """
    since_dt = _parse_since(since)
    project_ids = list(await _fetch_org_projects(db, org_slug))
    counts = await _fetch_pr_activity(project_ids, since_dt)
    login_users = await _fetch_login_users(db, org_slug)
    rows: list[PRActivityRow] = []
    for row in counts:
        login = str(row.get('author') or '')
        created = int(row.get('created_count') or 0)
        merged = int(row.get('merged_count') or 0)
        if not login or (created == 0 and merged == 0):
            continue
        user = login_users.get(login.lower())
        rows.append(
            PRActivityRow(
                login=login,
                email=user['email'] if user else None,
                display_name=user['display_name'] if user else None,
                avatar_url=user['avatar_url'] if user else None,
                created=created,
                open=int(row.get('open_count') or 0),
                closed=int(row.get('closed_count') or 0),
                merged=merged,
            )
        )
    rows.sort(key=lambda r: (r.merged, r.created, r.login), reverse=True)
    return PRActivityResponse(since=since_dt, members=len(rows), rows=rows)


@pull_requests_router.get('/reviewer-candidates')
async def pull_request_reviewer_candidates(
    org_slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('project:read')),
    ],
) -> dict[str, str]:
    """The GitHub login of each person who can be asked to review, by
    email. Only active members of the organization that have an active
    GitHub identity are in the result.
    """
    query: typing.LiteralString = """
    MATCH (u:User)-[:MEMBER_OF]->(:Organization {{slug: {org_slug}}})
    WHERE u.is_active = true
    RETURN u.email AS email
    """
    records = await db.execute(query, {'org_slug': org_slug}, ['email'])
    members = {graph.parse_agtype(r['email']) for r in records}
    users = await _fetch_login_users(db, org_slug)
    return {
        str(u['email']): login
        for login, u in users.items()
        if u['email'] in members
    }


class ReviewersRequest(pydantic.BaseModel):
    #: GitHub logins; GitHub allows 15 at most.
    reviewers: list[
        typing.Annotated[str, pydantic.StringConstraints(min_length=1)]
    ] = pydantic.Field(min_length=1, max_length=15)


@pull_requests_project_router.post('/{number}/reviewers', status_code=204)
async def request_pull_request_reviewers(
    org_slug: str,
    project_id: str,
    number: int,
    data: ReviewersRequest,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('project:write')),
    ],
) -> fastapi.Response:
    """Ask people to review the pull request ``number`` of the project,
    with the credential of the project's deployment Integration (the
    GitHub App), so the request comes from Imbi.

    Raises:
        400: The plugin of the project cannot request reviewers.
        403: The App is not installed on the repository, or a caller
            with no user has no ``integration:act-as-service``
            (``service_credential_forbidden``).
        404: No deployment Integration for the project.
        409: The App does not have ``Pull requests: write``
            (``github_permission_missing``).
        422: GitHub refused a reviewer (``reviewer_invalid``), for
            example a login that is not a collaborator.

    """
    # Local import: project_deployments imports projects, which imports
    # this module.
    from imbi.api.endpoints import project_deployments

    (
        handler,
        ctx,
        credentials,
    ) = await project_deployments.resolve_deployment_capability(
        db, org_slug=org_slug, project_id=project_id, caller=auth
    )
    try:
        await plugins.call_with_timeout(
            handler.request_reviewers(ctx, credentials, number, data.reviewers)
        )
    except NotImplementedError as e:
        raise fastapi.HTTPException(
            status_code=400,
            detail='The plugin of this project cannot request reviewers',
        ) from e
    except plugin_errors.PluginPermissionMissing as e:
        raise fastapi.HTTPException(
            status_code=409,
            detail={
                'error': 'github_permission_missing',
                'permission': e.permission,
                'message': 'Ask an admin to grant '
                f'{e.permission} to the GitHub App',
            },
        ) from e
    except httpx.HTTPStatusError as e:
        if e.response.status_code != http.HTTPStatus.UNPROCESSABLE_ENTITY:
            raise
        raise fastapi.HTTPException(
            status_code=422,
            detail={
                'error': 'reviewer_invalid',
                'message': 'GitHub refused a reviewer',
            },
        ) from e
    return fastapi.Response(status_code=204)
