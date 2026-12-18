"""Report the gates before a merge as a check on the pull request (ADR
0039).

GitHub controls the merge, so Imbi cannot refuse it. The repository must
require the status :data:`CONTEXT` from Imbi. GitHub then waits for it on
each pull request, so each open pull request of a project gets one from
the first gate on, also when no ticket links it.
"""

import datetime
import logging
import typing
import uuid
from collections import abc

import pydantic
from psycopg import rows as pg_rows
from psycopg.types import json as pg_json

from imbi.api import clickhouse_orgs, initiative_facts, plugins, tickets
from imbi.api import settings as api_settings
from imbi.api.tickets import stages
from imbi.common import clickhouse, graph
from imbi.common.plugins import errors as plugin_errors

LOGGER = logging.getLogger(__name__)

type Row = dict[str, typing.Any]
type Problem = typing.Literal[
    'not_required', 'any_source', 'no_permission', 'unsupported'
]

CONTEXT = 'imbi/approval'
#: How often Imbi asks again if a repository requires the check: soon
#: while it has a problem that a person can correct, else seldom.
RECHECK = datetime.timedelta(minutes=10)
RECHECK_DONE = datetime.timedelta(hours=6)
#: Status writes in one round. GitHub limits how fast an App can write;
#: the next round does the rest.
MAX_WRITES = 50
_EPOCH = datetime.datetime.fromtimestamp(0, datetime.UTC)

_OPEN: typing.LiteralString = (
    'SELECT toString(project_id) AS project_id,'
    " trimRight(lower(url), '/') AS link, head_sha"
    ' FROM pull_requests FINAL'
    ' WHERE project_id IN (SELECT project_id FROM project_ids)'
    " AND state = 'open' AND NOT merged AND head_sha <> ''"
)


class Status(typing.NamedTuple):
    """The status of a commit, as Imbi sends it to GitHub."""

    sha: str
    state: typing.Literal['pending', 'success']
    description: str
    url: str | None


class Project(typing.NamedTuple):
    """The statuses that the open pull requests of a project need."""

    org_slug: str
    org_id: str
    project_id: str
    known: Row | None
    statuses: dict[str, Status]
    initiatives: list[uuid.UUID]


class MergeCheck(pydantic.BaseModel):
    """A project whose pull requests wait for an approval."""

    project_id: str
    name: str
    slug: str
    problem: Problem | None = pydantic.Field(
        description='Why GitHub does not wait for the approval. '
        '``not_required``: the repository does not require the check '
        f'``{CONTEXT}`` on its default branch. ``any_source``: it requires '
        'the check from any source, so each token that can write '
        'statuses can pass it. ``no_permission``: the GitHub App cannot '
        'write commit statuses. ``unsupported``: the plugin of the '
        'project has no checks.'
    )


async def of_initiative(
    db: graph.Graph, org_slug: str, org_id: str, initiative_id: uuid.UUID
) -> list[MergeCheck]:
    async with db.pool.connection() as conn:
        cursor = await conn.execute(
            'SELECT project_id, problem FROM tickets.merge_checks'
            ' WHERE organization_id = %s AND %s = ANY(initiative_ids)',
            (org_id, initiative_id),
        )
        problems = dict(await cursor.fetchall())
    projects = await initiative_facts.projects_of(db, org_slug, problems)
    return sorted(
        (
            MergeCheck(
                project_id=id_,
                name=project['name'],
                slug=project['slug'],
                problem=problems[id_],
            )
            for id_, project in projects.items()
        ),
        key=lambda check: check.name.lower(),
    )


async def reconcile(db: graph.Graph, store: tickets.TicketStore) -> None:
    """Send each check that changed."""
    gated: dict[str, list[Row]] = {}
    for task in await store.gated():
        if stages.covering(task['stages'], {'merged'}):
            gated.setdefault(task['organization_id'], []).append(task)
    known: dict[str, dict[str, Row]] = {}
    async with (
        db.pool.connection() as conn,
        conn.cursor(row_factory=pg_rows.dict_row) as cursor,
    ):
        await cursor.execute('SELECT * FROM tickets.merge_checks')
        for row in await cursor.fetchall():
            known.setdefault(row['organization_id'], {})[row['project_id']] = (
                row
            )
    if not gated and not known:
        return
    found: list[Project] = []
    failed: list[str] = []
    for slug, org_id in await clickhouse_orgs.org_slug_ids(db):
        if org_id not in gated and org_id not in known:
            continue
        try:
            found += await _organization(
                db,
                store,
                slug,
                org_id,
                gated.get(org_id, []),
                known.get(org_id, {}),
            )
        except Exception:  # the next round tries again
            failed.append(org_id)
            LOGGER.exception('No merge checks for organization %s', org_id)
    waiting = _holds(found, failed, known)
    writes = iter(range(MAX_WRITES))
    for project in found:
        statuses = {
            link: _waiting(
                project.org_id,
                waiting.get((_repository(link), status.sha)),
                status,
            )
            for link, status in project.statuses.items()
        }
        try:
            await _project(db, project._replace(statuses=statuses), writes)
        except Exception:  # the next round tries again
            LOGGER.exception(
                'No merge checks for project %s', project.project_id
            )


def _holds(
    found: list[Project], failed: list[str], known: dict[str, dict[str, Row]]
) -> dict[tuple[str, str], tuple[str, Status]]:
    """The organization and status that hold each commit of a repository."""
    # GitHub keeps one status for each commit of a repository, also when
    # two pull requests, projects, or organizations have it: one that waits
    # is enough. A fork is a different repository.
    waiting: dict[tuple[str, str], tuple[str, Status]] = {}
    for project in found:
        for link, status in project.statuses.items():
            if status.state == 'pending':
                waiting.setdefault(
                    (_repository(link), status.sha), (project.org_id, status)
                )
    # An organization that Imbi could not read still waits where it waited.
    for org_id in failed:
        for row in known.get(org_id, {}).values():
            for link, value in row['sent'].items():
                status = Status(*value)
                if status.state == 'pending':
                    waiting.setdefault(
                        (_repository(link), status.sha), (org_id, status)
                    )
    return waiting


def _repository(link: str) -> str:
    """The repository of the link of a pull request."""
    return link.rsplit('/pull/', 1)[0]


def _waiting(
    org_id: str, waits: tuple[str, Status] | None, status: Status
) -> Status:
    """The status of a commit that waits in any organization. The ticket
    of a different organization stays hidden."""
    if waits is None:
        return status
    owner, found = waits
    if owner == org_id:
        return found
    return Status(status.sha, 'pending', 'An approval is open', None)


async def _organization(
    db: graph.Graph,
    store: tickets.TicketStore,
    org_slug: str,
    org_id: str,
    gated: list[Row],
    known: dict[str, Row],
) -> list[Project]:
    """The statuses that the pull requests of each project need."""
    # The endpoints import this module, and it imports the endpoints.
    from imbi.api import stage_approvals

    rows = [
        row
        for row in (
            await initiative_facts.pull_requests(
                url for task in gated for url in task['pr_urls']
            )
            if gated
            else []
        )
        if not row['merged'] and row['state'] != 'closed'
    ]
    # A ticket can link a repository of a different organization.
    projects = await initiative_facts.projects_of(
        db, org_slug, {row['project_id'] for row in rows} | known.keys()
    )
    if not projects:
        return []
    #: The rows of each link, in the projects of the organization.
    linked: dict[str, list[Row]] = {}
    for row in rows:
        if row['project_id'] in projects:
            linked.setdefault(row['link'], []).append(row)
    decisions = await store.decisions(task['id'] for task in gated)
    waits: dict[str, tuple[str, str]] = {}
    #: The commit of each linked pull request that the gates checked.
    checked: dict[str, str] = {}
    gated_links = {
        tickets.url_key(url) for task in gated for url in task['pr_urls']
    }
    initiatives: dict[str, set[uuid.UUID]] = {}
    for task in gated:
        for link in {tickets.url_key(url) for url in task['pr_urls']}:
            if not (found := linked.get(link)):
                continue
            row = found[0]
            checked[link] = row['head_sha']
            for each in found:
                initiatives.setdefault(each['project_id'], set()).add(
                    task['initiative_id']
                )
            for stage, reason in stage_approvals.open_gates(
                task,
                decisions.get(task['id'], {}),
                {'merged'},
                row,
                row['head_sha'],
            ):
                waits.setdefault(
                    link,
                    (
                        task['short_id'],
                        f'{task["short_id"]} waits at {stage}: {reason}',
                    ),
                )
    ui = api_settings.get_server_config().ui_url.rstrip('/')
    wanted: dict[str, dict[str, Status]] = {id_: {} for id_ in projects}
    for row in await clickhouse.query(
        _OPEN, project_ids=[(id_,) for id_ in projects]
    ):
        short_id, text = waits.get(row['link'], ('', 'No approval is open'))
        # A gated pull request that the gates did not check, or a push
        # after the check, is not approved: the next round checks it.
        moved = (
            row['link'] in gated_links
            and checked.get(row['link']) != row['head_sha']
        )
        wanted[row['project_id']][row['link']] = Status(
            row['head_sha'],
            'pending' if short_id or moved else 'success',
            'Imbi checks the new commit' if moved else text[:140],
            f'{ui}/tickets/{short_id}' if short_id and ui else None,
        )
    return [
        Project(
            org_slug,
            org_id,
            project_id,
            known.get(project_id),
            statuses,
            sorted(initiatives.get(project_id, ())),
        )
        for project_id, statuses in wanted.items()
    ]


async def _project(
    db: graph.Graph, project: Project, writes: abc.Iterator[int]
) -> None:
    """Send the checks of a project that changed, and keep what GitHub
    has now."""
    # As in _organization.
    from imbi.api.endpoints import project_deployments

    org_slug, org_id, project_id, known, wanted, initiatives = project

    now = datetime.datetime.now(datetime.UTC)
    problem: Problem | None = known['problem'] if known else 'not_required'
    stored: dict[str, list[typing.Any]] = known['sent'] if known else {}
    old = {k: Status(*v) for k, v in stored.items()}
    sent = {k: v for k, v in old.items() if k in wanted}
    checked_at = known['checked_at'] if known else _EPOCH
    blocked = problem in ('no_permission', 'unsupported')
    # A repository that GitHub may wait for is asked again before Imbi
    # forgets it.
    due = (not initiatives and problem == 'not_required') or (
        now - checked_at
        > (RECHECK_DONE if problem in (None, 'unsupported') else RECHECK)
    )
    # A recheck of a repository that requires the check sends each check
    # again, each 6 hours: GitHub can have lost one, for example when the
    # project changes its GitHub App. GitHub keeps at most 1000 statuses of
    # a commit, so a repository with a problem does not get them again.
    resend = due and problem is None
    changed = [k for k, v in wanted.items() if resend or old.get(k) != v]

    async def save() -> None:
        async with db.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO tickets.merge_checks (project_id,'
                ' organization_id, initiative_ids, problem, sent, checked_at)'
                ' VALUES (%s, %s, %s, %s, %s, %s)'
                ' ON CONFLICT (project_id) DO UPDATE SET'
                ' organization_id = excluded.organization_id,'
                ' initiative_ids = excluded.initiative_ids,'
                ' problem = excluded.problem, sent = excluded.sent,'
                ' checked_at = excluded.checked_at',
                (
                    project_id,
                    org_id,
                    initiatives,
                    problem,
                    pg_json.Jsonb(sent),
                    checked_at,
                ),
            )

    if due or (changed and not blocked):
        # Forget what GitHub had first: if the round stops after a write,
        # the next round sends it again.
        for link in changed:
            sent.pop(link, None)
        if changed:
            await save()
        try:
            (
                handler,
                ctx,
                credentials,
            ) = await project_deployments.watcher_capability(
                db, org_slug, project_id
            )
            wrote = False
            for link, _ in zip(changed, writes, strict=False):
                status = wanted[link]
                try:
                    await plugins.call_with_timeout(
                        handler.set_commit_status(
                            ctx,
                            credentials,
                            status.sha,
                            state=status.state,
                            context=CONTEXT,
                            description=status.description,
                            target_url=status.url,
                        )
                    )
                except (
                    NotImplementedError,
                    plugin_errors.PluginPermissionMissing,
                ):
                    raise
                except Exception:  # the next round sends it again
                    LOGGER.exception(
                        'No merge check for %s of project %s',
                        link,
                        project_id,
                    )
                    continue
                sent[link] = status
                wrote = True
            if due:
                found = await plugins.call_with_timeout(
                    handler.requires_status(ctx, credentials, CONTEXT)
                )
                # Only a write tells that the permission is back.
                if problem != 'no_permission' or wrote:
                    problem = None if found == 'required' else found
                checked_at = now
        except NotImplementedError:
            problem, checked_at = 'unsupported', now
        except plugin_errors.PluginPermissionMissing:
            problem, checked_at = 'no_permission', now
        except Exception:  # the next round tries again
            LOGGER.exception('No merge checks for project %s', project_id)
    if (
        not initiatives
        and checked_at == now
        and problem in ('not_required', 'unsupported')
    ):
        # No gate needs the check, and GitHub does not wait for it now.
        async with db.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM tickets.merge_checks WHERE project_id = %s',
                (project_id,),
            )
        return
    await save()
