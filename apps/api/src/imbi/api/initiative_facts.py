"""The facts that move the tickets of initiatives (ADR 0039).

A stage of a process can wait for a fact: each pull request of the ticket
is ready, merged, released, or deployed to an environment. Imbi already
stores these. :func:`reconcile` reads them for each open ticket of a
process with such a stage, and the store moves the tickets. The workflow
sweep (:mod:`imbi.api.workflows.sweeper`) calls it each round.
"""

import dataclasses
import datetime
import itertools
import logging
import typing
from collections import abc

from imbi.api import clickhouse_orgs, tickets
from imbi.api.tickets import stages
from imbi.common import clickhouse, graph, models
from imbi.common import deployments as deployment_nodes
from imbi.common.workflows.registry import get_ticket

LOGGER = logging.getLogger(__name__)

ACTOR = tickets.Actor('system', 'imbi-initiative-facts', 'api')

type Row = dict[str, typing.Any]

NEVER = datetime.datetime.min.replace(tzinfo=datetime.UTC)

#: The projects of ``ids`` that the organization has.
_PROJECTS: typing.LiteralString = """
MATCH (p:Project)-[:OWNED_BY]->(:Team)
      -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
WHERE p.id IN {ids}
OPTIONAL MATCH (p)-[:TYPE]->(pt:ProjectType)
WITH p, collect(coalesce(pt.deployable, false)) AS deployable,
     collect(coalesce(pt.releasable, false)) AS releasable
OPTIONAL MATCH (p)-[:DEPLOYED_IN]->(e:Environment)
RETURN p.id AS id, p.name AS name, p.slug AS slug,
       p.delivery_mode AS mode, deployable, releasable,
       collect(e.slug) AS environments
"""

#: ``created_at`` is ISO 8601 text in UTC, so the largest is the newest.
_RELEASES: typing.LiteralString = """
MATCH (p:Project)-[:HAS_RELEASE]->(r:Release)
WHERE p.id IN {ids} AND r.tag IS NOT NULL
RETURN p.id AS id, max(r.created_at) AS created_at
"""

#: A repository that several projects share has a row in each of them.
_PULL_REQUESTS: typing.LiteralString = (
    "SELECT trimRight(lower(p.url), '/') AS link,"
    ' toString(p.project_id) AS project_id,'
    ' argMax(p.state, p.recorded_at) AS state,'
    ' argMax(p.draft, p.recorded_at) AS draft,'
    ' max(p.merged) AS merged, max(p.merged_at) AS merged_at,'
    ' argMax(p.merge_commit_sha, p.recorded_at) AS sha,'
    ' argMax(p.head_sha, p.recorded_at) AS head_sha,'
    ' argMax(p.head_ref, p.recorded_at) AS head_ref'
    ' FROM pull_requests AS p FINAL'
    ' WHERE link IN (SELECT id FROM urls){where} GROUP BY link, project_id'
)

_COMMITS: typing.LiteralString = (
    'SELECT sha, coalesce(committed_at, authored_at) AS at'
    ' FROM commits FINAL'
    ' WHERE project_id IN (SELECT project_id FROM project_ids) AND '
)


@dataclasses.dataclass
class PullRequest:
    projects: set[str]
    state: get_ticket.PullRequestState
    #: When GitHub merged it, and the time of the commit that this made.
    merged_at: datetime.datetime = NEVER
    commit_at: datetime.datetime = NEVER
    #: The merge commit, lower case.
    sha: str = ''


@dataclasses.dataclass
class Work:
    """What Imbi knows about the pull requests of an organization."""

    pull_requests: dict[str, PullRequest]
    #: The environments of each project that deploys.
    environments: dict[str, set[str]] = dataclasses.field(
        default_factory=dict[str, set[str]]
    )
    #: The newest release of each project that releases.
    released: dict[str, datetime.datetime] = dataclasses.field(
        default_factory=dict[str, datetime.datetime]
    )
    #: The time of the commit that each project and environment serves.
    serving: dict[tuple[str, str], datetime.datetime] = dataclasses.field(
        default_factory=dict[tuple[str, str], datetime.datetime]
    )
    #: The newest deployment, when it failed: its id, and the time of its
    #: commit.
    failed: dict[tuple[str, str], tuple[str, datetime.datetime]] = (
        dataclasses.field(
            default_factory=dict[
                tuple[str, str], tuple[str, datetime.datetime]
            ]
        )
    )
    #: What each project and environment serves, and its newest
    #: deployment.
    states: dict[tuple[str, str], deployment_nodes.EnvironmentReleaseState] = (
        dataclasses.field(
            default_factory=dict[
                tuple[str, str], deployment_nodes.EnvironmentReleaseState
            ]
        )
    )


def _reached(work: Work, pr: PullRequest, key: str) -> bool | None:
    """Whether the fact is true for the pull request. ``None``: it does
    not apply to its projects, and the merge is all there is."""
    if key == 'pr_ready':
        return pr.state in ('open', 'merged')
    if pr.state != 'merged':
        return False
    if key == 'merged':
        return True
    if NEVER in (pr.merged_at, pr.commit_at):
        # Not known yet: a deployment or a release cannot be compared.
        return False
    if env := key.partition(':')[2]:
        there = [p for p in pr.projects if env in work.environments.get(p, ())]
        if there:
            # ponytail: by the time of the commit, as Imbi stores no
            # ancestry. A branch that is cut before the merge and gets a
            # commit after it looks as if it has the merge.
            return any(
                work.serving.get((p, env), NEVER) >= pr.commit_at
                for p in there
            )
    releases = [work.released[p] for p in pr.projects if p in work.released]
    if not releases:
        return None
    released = any(at >= pr.merged_at for at in releases)
    return None if released and env else released


def facts_of(
    work: Work, urls: abc.Iterable[str], keys: abc.Iterable[str]
) -> dict[str, bool]:
    """The facts of ``keys`` that are true for all the pull requests of a
    ticket, as :data:`stages.Facts`. One that closed with no merge does
    not count. One that Imbi does not know is not ready."""
    found = [work.pull_requests.get(tickets.url_key(url)) for url in urls]
    prs = [pr for pr in found if pr is None or pr.state != 'closed']
    if not prs or None in prs:
        return {}
    facts: dict[str, bool] = {}
    for key in keys:
        reached = [_reached(work, pr, key) for pr in prs if pr]
        if False not in reached:
            facts[key] = True in reached
    return facts


def failed_of(
    work: Work,
    urls: abc.Iterable[str],
    env: str,
    told: abc.Container[str] = (),
) -> Row | None:
    """The newest deployment of a project to ``env``, when it failed and
    had a merge of the ticket, and the holder was not ``told``."""
    for url in urls:
        pr = work.pull_requests.get(tickets.url_key(url))
        if pr is None or pr.state != 'merged':
            continue
        for project in pr.projects:
            deployment, at = work.failed.get((project, env), ('', NEVER))
            if deployment and deployment not in told and at >= pr.commit_at:
                return {
                    'deployment_id': deployment,
                    'environment': env,
                    'project_id': project,
                }
    return None


async def pull_requests(
    urls: abc.Iterable[str], project_id: str | None = None
) -> list[Row]:
    """The rows of the pull requests, by ``link``, the key of the URL."""
    where = ' AND p.project_id = {project_id:String}' if project_id else ''
    return await clickhouse.query(
        _PULL_REQUESTS.format(where=where),
        {'project_id': project_id} if project_id else {},
        tables={'urls': sorted({tickets.url_key(url) for url in urls})},
    )


async def repositories(project_id: str) -> set[str]:
    """The repositories of the pull requests that the project synced, as
    the part of a ``link`` before ``/pull/``."""
    rows = await clickhouse.query(
        "SELECT DISTINCT replaceRegexpOne(trimRight(lower(url), '/'),"
        " '/pull/[0-9]+$', '') AS repository FROM pull_requests"
        ' WHERE project_id = {project_id:String}',
        {'project_id': project_id},
    )
    return {row['repository'] for row in rows}


async def projects_of(
    db: graph.Graph, org_slug: str, ids: abc.Iterable[str]
) -> dict[str, Row]:
    """The projects that are in the organization, by id."""
    return {
        str(project['id']): project
        for project in await _graph_rows(
            db,
            _PROJECTS,
            {'org_slug': org_slug, 'ids': sorted(ids)},
            [
                'id',
                'name',
                'slug',
                'mode',
                'deployable',
                'releasable',
                'environments',
            ],
        )
    }


async def pull_request_states(
    db: graph.Graph, org_slug: str, urls: abc.Collection[str]
) -> dict[str, get_ticket.PullRequestState]:
    """The states of the pull requests that a project of the organization
    synced, by the key of the URL."""
    work = await _read(db, org_slug, urls, ())
    return {link: pr.state for link, pr in work.pull_requests.items()}


async def _read(
    db: graph.Graph,
    org_slug: str,
    urls: abc.Collection[str],
    keys: abc.Collection[str],
) -> Work:
    """Read the pull requests, then what ``keys`` need to know about
    their projects."""
    # It imports imbi.api.workflows, which imports this module.
    from imbi.api.workflows import ticket_steps

    work = Work({})
    if not urls:
        return work
    rows = await pull_requests(urls)
    ids = sorted({row['project_id'] for row in rows})
    projects = await projects_of(db, org_slug, ids)
    # A project that did not sync the merge yet does not hide it.
    rows = sorted(
        (row for row in rows if row['project_id'] in projects),
        key=lambda row: not row['merged'],
    )
    for row in rows:
        merged_at = clickhouse.as_utc_or_none(row['merged_at']) or NEVER
        work.pull_requests.setdefault(
            row['link'],
            PullRequest(
                set(),
                ticket_steps._state(row),  # pyright: ignore[reportPrivateUsage]
                merged_at,
                merged_at,
                str(row['sha'] or '').lower(),
            ),
        ).projects.add(row['project_id'])
    # Each project of a merged pull request, also one that did not sync
    # the merge yet.
    ids = sorted(
        {
            project
            for pr in work.pull_requests.values()
            if pr.state == 'merged'
            for project in pr.projects
        }
    )
    deploys = any(key.startswith('deployed:') for key in keys)
    if not ids or not (deploys or 'released' in keys):
        return work
    for id_ in ids:
        project = projects[id_]
        delivery = models.resolve_delivery(
            project['mode'],
            deployable=any(project['deployable']),
            releasable=any(project['releasable']),
        )
        if delivery.deployable:
            work.environments[id_] = {str(e) for e in project['environments']}
        if delivery.releasable:
            work.released[id_] = NEVER
    for release in await _graph_rows(
        db, _RELEASES, {'ids': sorted(work.released)}, ['id', 'created_at']
    ):
        if release['created_at']:
            work.released[str(release['id'])] = deployment_nodes.as_utc(
                datetime.datetime.fromisoformat(release['created_at'])
            )
    if deploys:
        await _read_deployments(db, work, ids, rows)
    return work


async def _graph_rows(
    db: graph.Graph, query: typing.LiteralString, params: Row, names: list[str]
) -> list[Row]:
    return [
        {key: graph.parse_agtype(value) for key, value in row.items()}
        for row in await db.execute(query, params, names)
    ]


async def _read_deployments(
    db: graph.Graph, work: Work, ids: list[str], rows: list[Row]
) -> None:
    """Set what each project serves, and the time of each commit."""
    states = await deployment_nodes.current_and_latest_from_state(db, ids)
    commits = await commit_times(
        ids,
        {str(row['sha']).lower() for row in rows if row['merged']}
        | {
            sha_of(deployment)
            for state in states
            for deployment in (state.current, state.latest)
            if deployment
        },
    )
    for row in rows:
        pr = work.pull_requests[row['link']]
        pr.commit_at = commits.get(str(row['sha']).lower(), pr.commit_at)

    def commit_at(
        deployment: deployment_nodes.ProjectDeployment,
    ) -> datetime.datetime:
        # A commit that is not synced: the start of the deployment.
        return commits.get(sha_of(deployment)) or deployment_nodes.started_at(
            deployment
        )

    for state in states:
        place = (state.project_id, str(state.environment.get('slug')))
        work.states[place] = state
        if state.current:
            work.serving[place] = commit_at(state.current)
        if state.latest.event.status == 'failed' and state.latest.id:
            work.failed[place] = (state.latest.id, commit_at(state.latest))


def sha_of(deployment: deployment_nodes.ProjectDeployment) -> str:
    return str((deployment.release or {}).get('committish') or '').lower()


async def commit_times(
    project_ids: list[str], shas: set[str]
) -> dict[str, datetime.datetime]:
    """The time of each commit, by the form in ``shas``, which can be the
    short one."""
    full = [sha for sha in shas if len(sha) == 40]
    short = {sha for sha in shas if 7 <= len(sha) < 40}
    found: dict[str, datetime.datetime] = {}
    # One query for each form: only the full one can use the sort key.
    for where, wanted in (
        ('sha IN {shas:Array(String)}', full),
        (
            'substring(sha, 1, 7) IN {shas:Array(String)}',
            [s[:7] for s in short],
        ),
    ):
        if not wanted:
            continue
        for row in await clickhouse.query(
            _COMMITS + where,
            {'shas': wanted},
            project_ids=[(p,) for p in project_ids],
        ):
            sha, at = str(row['sha']), deployment_nodes.as_utc(row['at'])
            found[sha] = at
            found.update(
                dict.fromkeys((s for s in short if sha.startswith(s)), at)
            )
    return found


async def reconcile(db: graph.Graph, tasks: tickets.TicketStore) -> None:
    """Move each ticket that a fact moves, or record the move. Then
    queue the promotions that their stages ask for, and act on the checks
    that failed after a promotion (:mod:`imbi.api.initiative_promote`)."""
    # It imports this module.
    from imbi.api import initiative_promote

    found = await tasks.waits_for_facts(
        str(ACTOR.id), initiative_promote.WATCH_CLOSED
    )
    if not found:
        return
    slugs = {
        org_id: slug for slug, org_id in await clickhouse_orgs.org_slug_ids(db)
    }
    for org_id, group in itertools.groupby(
        sorted(found, key=lambda t: t['organization_id']),
        key=lambda t: t['organization_id'],
    ):
        rows = list(group)
        waiting = [task for task in rows if task['status'] != 'closed']
        try:
            work = await _read(
                db,
                slugs.get(org_id, ''),
                {url for task in waiting for url in task['pr_urls']},
                {key for task in waiting for key in _keys(task['stages'])},
            )
        except Exception:  # the next round tries again
            LOGGER.exception('No facts for organization %s', org_id)
        else:
            for task in waiting:
                await _observe(tasks, work, task)
            # The stages of the rows are from before the moves: a ticket
            # that reached a stage that promotes is planned in the next
            # round.
            await initiative_promote.plan(
                db, tasks, org_id, slugs.get(org_id, ''), work, waiting
            )
        try:
            await initiative_promote.react(db, tasks, org_id, rows)
        except Exception:  # the next round tries again
            LOGGER.exception('No action on the checks of %s', org_id)


def _keys(table: list[Row]) -> set[str]:
    return {key for stage in table if (key := stages.fact_key(stage))}


async def _observe(tasks: tickets.TicketStore, work: Work, task: Row) -> None:
    table, urls = task['stages'], task['pr_urls']
    facts = facts_of(work, urls, _keys(table) | {'merged'})
    at = stages.place(table, task)
    env = table[at].get('environment') if 0 <= at < len(table) else None
    failed = (
        failed_of(work, urls, env, task['told'])
        if env and not task['record_only']
        else None
    )
    known: list[str] = task['facts'] or []
    # A fact that does not apply is not kept, but it can move the ticket.
    if (
        stages.true_keys(facts) == known
        and not failed
        and stages.follow(table, at, known, facts) is None
    ):
        return
    try:
        await tasks.observe_facts(
            task['organization_id'],
            task['short_id'],
            task['initiative_id'],
            urls,
            facts,
            failed,
            ACTOR,
        )
    except tickets.TaskNotFound, tickets.TaskClosed:
        return
    except Exception:  # the next round tries again
        LOGGER.exception('The facts did not move %s', task['short_id'])
