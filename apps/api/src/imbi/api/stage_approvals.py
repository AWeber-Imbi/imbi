"""Refuse an action that a gate of a process covers (ADR 0039).

A gate before the stage that waits for ``deployed: production`` covers
each deployment to production that has a change of the ticket, and a gate
before ``released`` covers each release. The check goes from the tickets
that miss an approval to the commit, and not from the commits of the
deployment to their tickets. So what Imbi does not know refuses the
action, and a change that the environment already serves does not: a
rollback has no gate.

An approval covers the newest commit that each pull request of the ticket
had at that time. A new commit or a new pull request needs a new one.
"""

import asyncio
import contextlib
import dataclasses
import datetime
import logging
import typing
from collections import abc

import fastapi

from imbi.api import initiative_facts, release_periods, tickets
from imbi.api.endpoints import _helpers
from imbi.api.tickets import stages
from imbi.common import clickhouse, graph
from imbi.common import deployments as deployment_nodes
from imbi.common.auth import core

type Row = dict[str, typing.Any]
#: Whether the commit ``head`` has the commit ``commit``, from git.
type Contains = abc.Callable[[str, str], abc.Awaitable[bool]]

#: The ``detail.error`` of the 409.
ERROR = 'stage_approval_required'

LOGGER = logging.getLogger(__name__)

_RELEASES: typing.LiteralString = """
MATCH (p:Project {{id: {project_id}}})-[:HAS_RELEASE]->(r:Release)
WHERE r.tag <> {tag} AND r.created_at IS NOT NULL
  AND r.gate_refused IS NULL
RETURN r.committish AS committish ORDER BY r.created_at DESC LIMIT 1
"""


@dataclasses.dataclass
class Target:
    """What an action ships. ``at``: the time of its commit, ``None`` when
    Imbi does not know it. ``since``: the commit that is there now."""

    sha: str
    #: The commit that the place has now, if Imbi knows it.
    now: str
    branch: str
    at: datetime.datetime | None
    since: datetime.datetime
    #: No pull request is known to have the commit, so each one can.
    blind: bool = False


async def approved_commits(urls: list[str]) -> dict[str, str]:
    """The commit of each pull request that an approval covers now."""
    rows = await initiative_facts.pull_requests(urls)
    return {row['link']: found[0] for row in rows if (found := _versions(row))}


def _versions(row: Row) -> list[str]:
    """The commits that name the content of a pull request. The merge
    commit is for a merge from before Imbi stored the head commit."""
    merge = row['sha'] if row['merged'] else ''
    return [sha for sha in (row['head_sha'], merge) if sha]


def open_gates(
    task: Row,
    decisions: Row,
    keys: abc.Container[str],
    row: Row,
    sha: str | None,
) -> list[tuple[str, str]]:
    """The gates that cover the action and that did not approve the pull
    request ``row``, with the reason. An open pull request ships as the
    commit ``sha``: the head commit that Imbi stores can be old."""
    versions = _versions(row) if row['merged'] else [sha or '']
    table: list[Row] = task['stages']
    at = stages.place(table, task)
    found: list[tuple[str, str]] = []
    for i in stages.covering(table, keys):
        name = str(table[i]['stage'])
        decision: Row = decisions.get(name) or {}
        commits: dict[str, str] = decision.get('commits') or {}
        commit = commits.get(row['link'])
        if decision.get('decision') != 'yes' or (
            task['status'] != 'closed' and at <= i
        ):
            found.append((name, 'it has no approval'))
        elif not commit or commit not in versions:
            found.append((name, 'its approval is for another commit'))
    return found


async def ships(
    target: Target, row: Row, contains: Contains | None = None
) -> bool:
    """Whether the action ships the pull request and the place does not
    have it. With ``contains``, git tells. A failed answer ships it, so
    the check fails closed."""
    if row['state'] == 'closed' and not row['merged']:
        return False
    if contains is not None and not target.blind and target.sha:

        async def has(head: str, commit: str, failed: bool) -> bool:
            try:
                return await contains(head, commit)
            except Exception:  # noqa: BLE001 - fail closed
                LOGGER.warning('No compare of %s and %s', head, commit)
                return failed

        commit = str(row['sha'] if row['merged'] else row['head_sha'])
        # Git can only add an open pull request: after a force push, the
        # head that Imbi has is not in its branch.
        if not commit or (not row['merged'] and _ships_by_time(target, row)):
            return True
        return await has(target.sha, commit, True) and not (
            row['merged']
            and target.now
            and await has(target.now, commit, False)
        )
    return _ships_by_time(target, row)


async def _ships_nothing_new(
    target: Target, contains: Contains | None
) -> bool:
    """Whether the place has the commit already: the same commit, or a
    rollback that git proves. A failed answer is no, so it fails closed."""
    if not target.sha or not target.now:
        return False
    if target.sha == target.now:
        return True
    if contains is None:
        return False
    try:
        return await contains(target.now, target.sha)
    except Exception:  # noqa: BLE001 - fail closed
        LOGGER.warning('No compare of %s and %s', target.now, target.sha)
        return False


def _ships_by_time(target: Target, row: Row) -> bool:
    """:func:`ships` with no git. Imbi stores no ancestry, so it is by the
    time of the commit."""
    if not row['merged']:
        return row['state'] != 'closed' and (
            target.blind
            or row['head_sha'] == target.sha
            or bool(row['head_ref'] and row['head_ref'] == target.branch)
        )
    # A merge with no known time ships: the check fails closed.
    return row['at'] == initiative_facts.NEVER or (
        row['at'] > target.since
        and (target.at is None or row['at'] <= target.at)
    )


#: A release that the gate refused is not the baseline of a later one.
_REFUSED: typing.LiteralString = """
MATCH (r:Release {{id: {release_id}}}) SET r.gate_refused = true
"""


async def assert_approved(
    db: graph.Graph,
    project_id: str,
    environment: str | None,
    refs: abc.Sequence[str],
    *,
    new_tag: str | None = None,
    built: bool = False,
    contains: Contains | None = None,
    release_id: str | None = None,
) -> str | None:
    """Raise 409 ``stage_approval_required`` when the action ships a change
    of a ticket that a gate did not approve.

    ``environment``: ``None`` for a release. With a ``new_tag``, a deployment
    is a release too. ``refs`` and ``new_tag``: see
    :func:`release_periods.assert_not_in_release_period`. ``built``: a
    build made the commit, so it can be too new for Imbi to know it.
    ``contains``: git, to find the changes that the action ships. With
    none, Imbi compares the times of the commits. ``release_id``: the
    release that a build made. A refusal marks it, so a later release
    does not take it as the commit that is there now.

    Returns the full sha that it checked, or ``None`` when no gate covers
    the project. The caller dispatches the name of a ref, so it must check
    that the ref still names this sha.
    """
    store = tickets.TicketStore(db.pool)
    gated = await store.gated(
        await _helpers.lookup_project_organization_id(db, project_id)
    )
    if not gated:
        return None
    keys = await _keys(db, project_id, environment, gated)
    if new_tag:
        keys.add('released')
    gated = [t for t in gated if stages.covering(t['stages'], keys)]
    if not gated:
        return None
    rows = {
        row['link']: row
        for row in await initiative_facts.pull_requests(
            (url for task in gated for url in task['pr_urls']), project_id
        )
    }
    covered = [
        (task, rows[link])
        for task in gated
        for link in {tickets.url_key(url) for url in task['pr_urls']}
        if link in rows
    ]
    unsynced = await _unsynced(store, project_id, gated, rows, keys)
    if not covered and not unsynced:
        return None
    sha = await release_periods.one_commit(project_id, refs, new_tag)
    decisions = await store.decisions({task['id'] for task, _ in covered})
    missing = [
        (task, row, gates)
        for task, row in covered
        if (
            gates := open_gates(
                task, decisions.get(task['id'], {}), keys, row, sha
            )
        )
    ]
    if not missing and not unsynced:
        return sha
    target = await _target(
        db, project_id, environment, sha or '', new_tag, rows.values()
    )
    target.blind = (
        target.at is None
        and not built
        and all(row['head_sha'] != sha for row in rows.values())
    )
    if unsynced and await _ships_nothing_new(target, contains):
        unsynced = []
    refused = unsynced + [
        {
            'ticket': task['short_id'],
            'stage': stage,
            'pull_request': row['link'],
            'reason': reason,
        }
        for task, row, gates in missing
        if await ships(target, row, contains)
        for stage, reason in gates
    ]
    if not refused:
        return sha
    if release_id:
        await db.execute(_REFUSED, {'release_id': release_id}, [])
    names = '; '.join(
        f'{r["ticket"]} waits at {r["stage"]!r}: {r["reason"]}'
        for r in refused[:5]
    )
    raise fastapi.HTTPException(
        status_code=409,
        detail={
            'error': ERROR,
            'message': (
                f'This has changes that need an approval. {names}. '
                'To get an approval, move the ticket back to that stage, and '
                'reopen it first if it is closed.'
            )
            + (
                ' Imbi does not know this commit, so it checked all the '
                'open changes of the project.'
                if target.at is None
                else ''
            ),
            'approvals': refused,
        },
    )


#: How long a new pull request link that Imbi has not read stops a
#: deployment.
UNSYNCED_WAIT = datetime.timedelta(hours=1)


async def _unsynced(
    store: tickets.TicketStore,
    project_id: str,
    gated: list[Row],
    rows: abc.Mapping[str, Row],
    keys: abc.Container[str],
) -> list[dict[str, str]]:
    """The refusals for the pull requests of ``gated`` that Imbi does not
    know yet in a repository of the project. Imbi cannot tell whether
    such a change ships, so it refuses until the sync reads it. A pull
    request of another repository is not a change of this project. Only a
    link from the last hour counts: the sync reads a real pull request in
    minutes, and a link that never syncs must not stop deployments."""
    links = [
        (task, link)
        for task in gated
        for link in sorted({tickets.url_key(url) for url in task['pr_urls']})
        if link not in rows
    ]
    if not links:
        return []
    new = await store.new_pull_request_links(
        {link for _, link in links}, UNSYNCED_WAIT
    )
    links = [(task, link) for task, link in links if link in new]
    if not links:
        return []
    repositories = await initiative_facts.repositories(project_id)
    return [
        {
            'ticket': task['short_id'],
            'stage': task['stages'][stages.covering(task['stages'], keys)[-1]][
                'stage'
            ],
            'pull_request': link,
            'reason': 'Imbi has not read this pull request yet; try again '
            'in a minute',
        }
        for task, link in links
        if link.rsplit('/pull/', 1)[0] in repositories
    ]


async def _keys(
    db: graph.Graph,
    project_id: str,
    environment: str | None,
    gated: list[Row],
) -> set[str]:
    """The facts that the action makes true. The release of a project
    that does not deploy to an environment is its deployment there."""
    if environment is not None:
        return {f'deployed:{environment}'}
    rows = await db.execute(
        'MATCH (:Project {{id: {project_id}}})-[:DEPLOYED_IN]->'
        '(e:Environment) RETURN e.slug AS slug',
        {'project_id': project_id},
        ['slug'],
    )
    deploys = {f'deployed:{graph.parse_agtype(row["slug"])}' for row in rows}
    named = {
        key
        for task in gated
        for stage in task['stages']
        if (key := stages.fact_key(stage)) and key.startswith('deployed:')
    }
    return {'released'} | (named - deploys)


async def _target(
    db: graph.Graph,
    project_id: str,
    environment: str | None,
    sha: str,
    tag: str | None,
    rows: abc.Collection[Row],
) -> Target:
    """Read the commit that ships and the commit that is there now, and
    set the time of each merge as ``at``."""
    if environment is None:
        found = await db.execute(
            _RELEASES,
            {'project_id': project_id, 'tag': tag or ''},
            ['committish'],
        )
        now = str(
            graph.parse_agtype(found[0]['committish']) if found else ''
        ).lower()
    else:
        now = next(
            (
                initiative_facts.sha_of(state.current)
                for state in (
                    await deployment_nodes.current_and_latest_from_state(
                        db, [project_id]
                    )
                )
                if state.current
                and state.environment.get('slug') == environment
            ),
            '',
        )
    wanted = {now, sha} | {str(r['sha']).lower() for r in rows}
    times, branch = await asyncio.gather(
        initiative_facts.commit_times([project_id], wanted),
        clickhouse.query(
            'SELECT ref FROM commits FINAL WHERE'
            ' project_id = {project_id:String} AND sha = {sha:String}',
            {'project_id': project_id, 'sha': sha},
        ),
    )
    for row in rows:
        row['at'] = (
            times.get(str(row['sha']).lower())
            or clickhouse.as_utc_or_none(row['merged_at'])
            or initiative_facts.NEVER
        )
    return Target(
        sha=sha,
        now=now,
        branch=str(branch[0]['ref']) if branch else '',
        at=times.get(sha),
        since=times.get(now, initiative_facts.NEVER),
    )


async def agent_record(
    request: fastapi.Request, project_id: str, db: graph.Pool
) -> None:
    """A dependency of the routes that record a release or a deployment.

    The check trusts these records for what a place has now. So an agent
    records nothing there while a change of the project needs an approval.
    The environment comes from the path only: a release names none.
    """
    scheme, _, token = request.headers.get('authorization', '').partition(' ')
    if scheme.lower() == 'bearer' and core.is_agent_api_token(token.strip()):
        await assert_approved(
            db, project_id, request.path_params.get('env_slug'), []
        )


@contextlib.asynccontextmanager
async def hook() -> abc.AsyncGenerator[None]:
    """Give the ticket store the commits that an approval covers."""
    tickets.register_commit_reader(approved_commits)
    try:
        yield
    finally:
        tickets.register_commit_reader(None)
