"""An environment can require the approval of a person for each deploy
to it (ADR 0039, J24).

The environment names the team that approves. The approval is for one
commit of one project in that environment, with or without a ticket.
"""

import contextlib
import datetime
import typing
from collections import abc

import fastapi
import psycopg
import pydantic
from psycopg import rows

from imbi.api import release_periods
from imbi.common import graph
from imbi.common.plugins import base as plugin_base

ERROR = 'deploy_approval_required'
_EPOCH = datetime.datetime.min.replace(tzinfo=datetime.UTC)

_TEAM: typing.LiteralString = """
MATCH (e:Environment {{slug: {environment}}})
      -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
RETURN e.approval_team AS team, e.approval_team_since AS since
"""

_TEAM_EXISTS: typing.LiteralString = """
MATCH (t:Team {{slug: {team}}})
      -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
RETURN t.slug AS slug
"""

_NAMED_BY: typing.LiteralString = """
MATCH (e:Environment {{approval_team: {team}}})
      -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
RETURN e.slug AS slug
"""

_MEMBER: typing.LiteralString = """
MATCH (:User {{email: {email}}})-[m:MEMBER_OF]->(t:Team {{slug: {team}}})
      -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
RETURN m.since AS since
"""


class DeployApproval(pydantic.BaseModel):
    """The approval of a person for the deploy of one commit."""

    environment: str
    sha: str
    #: The team of the environment at the time of the approval. A change
    #: of the team voids the approvals of the team before it.
    team: str
    approved_by: str
    reason: str | None
    override: bool


class Team(typing.NamedTuple):
    """The team that approves each deploy to an environment, and when a
    person set it. Only approvals since then count."""

    slug: str
    since: datetime.datetime


async def database_now(
    db: graph.Graph, conn: psycopg.AsyncConnection[typing.Any] | None = None
) -> datetime.datetime:
    """The time on the clock of the database. The team time and the time
    of each approval both use it, so a difference between the clocks of
    the API instances cannot change their order."""
    if conn is not None:
        row = await (await conn.execute('SELECT now()')).fetchone()
    else:
        async with db.pool.connection() as own:
            row = await (await own.execute('SELECT now()')).fetchone()
    assert row is not None  # noqa: S101 - SELECT now() has one row
    return typing.cast('datetime.datetime', row[0])


async def team_exists(
    db: graph.Graph,
    org_slug: str,
    team: str,
    conn: psycopg.AsyncConnection[typing.Any] | None = None,
) -> bool:
    """Whether ``team`` is a team of the organization."""
    return bool(
        await db.execute(
            _TEAM_EXISTS,
            {'team': team, 'org_slug': org_slug},
            ['slug'],
            conn=conn,
        )
    )


async def environments_of(
    db: graph.Graph,
    org_slug: str,
    team: str,
    conn: psycopg.AsyncConnection[typing.Any] | None = None,
) -> list[str]:
    """The environments for which ``team`` approves each deploy."""
    found = await db.execute(
        _NAMED_BY, {'team': team, 'org_slug': org_slug}, ['slug'], conn=conn
    )
    return sorted(str(graph.parse_agtype(row['slug'])) for row in found)


async def team_of(
    db: graph.Graph, org_slug: str, environment: str
) -> Team | None:
    """``None``: the environment needs no approval."""
    rows = await db.execute(
        _TEAM,
        {'environment': environment, 'org_slug': org_slug},
        ['team', 'since'],
    )
    team = graph.parse_agtype(rows[0]['team']) if rows else None
    if not team:
        return None
    since = graph.parse_agtype(rows[0]['since'])
    return Team(
        str(team),
        datetime.datetime.fromisoformat(since) if since else _EPOCH,
    )


@contextlib.asynccontextmanager
async def team_lock(
    db: graph.Graph, org_slug: str, team: str | None
) -> abc.AsyncGenerator[psycopg.AsyncConnection[typing.Any] | None]:
    """Hold the lock of an Approval Team while a change commits. A change
    of the team (slug, delete, members) and an environment that names
    the team check each other under this lock, so neither misses the
    other. Yields the connection that holds the lock: run the guarded
    work on it, so a request uses one connection of the pool. No team:
    no lock, and ``None``. A team that is locked: 409."""
    if not team:
        yield None
        return
    async with db.pool.connection() as conn, conn.transaction():
        cursor = await conn.execute(
            'SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))',
            (f'approval-team:{org_slug}:{team}',),
        )
        row = await cursor.fetchone()
        # A request that waited here would hold a connection of the
        # pool while it waits: refuse at once instead.
        if not (row and row[0]):
            raise fastapi.HTTPException(
                status_code=409,
                detail=(
                    f'Another change of the team {team!r} is in progress; '
                    'try again'
                ),
            )
        yield conn


async def member_since(
    db: graph.Graph, org_slug: str, team: str, email: str
) -> datetime.datetime | None:
    """When the person joined the team, or ``None`` when the person is
    not a member. A member from before Imbi kept the time joins at the
    start of time."""
    found = await db.execute(
        _MEMBER,
        {'email': email, 'team': team, 'org_slug': org_slug},
        ['since'],
    )
    if not found:
        return None
    since = graph.parse_agtype(found[0]['since'])
    return datetime.datetime.fromisoformat(since) if since else _EPOCH


async def is_member(
    db: graph.Graph, org_slug: str, team: str, email: str
) -> bool:
    return await member_since(db, org_slug, team, email) is not None


async def _counts(
    db: graph.Graph, org_slug: str, team: str, row: dict[str, typing.Any]
) -> bool:
    """An override counts. The approval of a member counts only when the
    person is a member now and was one when the approval was made, so a
    person who left and joined again needs a new approval."""
    if row['override']:
        return True
    since = await member_since(db, org_slug, team, row['approved_by'])
    return since is not None and row['created_at'] >= since


async def approvals(
    db: graph.Graph, project_id: str, environment: str | None = None
) -> list[DeployApproval]:
    """The newest approvals of the project, at most 100."""
    async with (
        db.pool.connection() as conn,
        conn.cursor(row_factory=rows.class_row(DeployApproval)) as cursor,
    ):
        await cursor.execute(
            'SELECT environment, sha, team, approved_by, reason, override'
            ' FROM tickets.deploy_approvals WHERE project_id = %s'
            ' AND (%s::text IS NULL OR environment = %s)'
            ' ORDER BY created_at DESC LIMIT 100',
            (project_id, environment, environment),
        )
        return await cursor.fetchall()


async def _approved(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    environment: str,
    team: Team,
    shas: list[str],
) -> set[str]:
    """The ``shas`` that the team approved since it was set, with an
    approval that still counts."""
    async with (
        db.pool.connection() as conn,
        conn.cursor(row_factory=rows.dict_row) as cursor,
    ):
        await cursor.execute(
            'SELECT sha, approved_by, override, created_at'
            ' FROM tickets.deploy_approvals'
            ' WHERE project_id = %s AND environment = %s AND team = %s'
            ' AND sha = ANY(%s) AND created_at >= %s',
            (project_id, environment, team.slug, shas, team.since),
        )
        found = await cursor.fetchall()
    return {
        row['sha']
        for row in found
        if await _counts(db, org_slug, team.slug, row)
    }


async def approve(
    db: graph.Graph,
    org_slug: str,
    org_id: str,
    project_id: str,
    approval: DeployApproval,
    since: datetime.datetime,
) -> DeployApproval:
    """Store the approval, and return the approval that counts: an
    approval of the same commit that still counts stays. An override
    since ``since`` always stays, also when another approval writes at
    the same time."""
    key = (project_id, approval.environment, approval.sha, approval.team)
    async with (
        db.pool.connection() as conn,
        conn.cursor(row_factory=rows.dict_row) as cursor,
    ):
        await cursor.execute(
            'SELECT environment, sha, team, approved_by, reason, override,'
            ' created_at FROM tickets.deploy_approvals WHERE project_id = %s'
            ' AND environment = %s AND sha = %s AND team = %s'
            ' AND created_at >= %s',
            (*key, since),
        )
        kept = await cursor.fetchone()
    if kept and await _counts(db, org_slug, approval.team, kept):
        del kept['created_at']
        return DeployApproval(**kept)
    async with (
        db.pool.connection() as conn,
        conn.cursor(row_factory=rows.class_row(DeployApproval)) as cursor,
    ):
        await cursor.execute(
            'INSERT INTO tickets.deploy_approvals AS a (organization_id,'
            ' project_id, environment, sha, team, approved_by, reason,'
            ' override) VALUES (%(org)s, %(project)s, %(environment)s,'
            ' %(sha)s, %(team)s, %(approved_by)s, %(reason)s, %(override)s)'
            ' ON CONFLICT (project_id, environment, sha, team) DO UPDATE SET'
            ' approved_by = excluded.approved_by, reason = excluded.reason,'
            ' override = excluded.override, created_at = now()'
            ' WHERE NOT (a.override AND a.created_at >= %(since)s)'
            ' RETURNING environment, sha, team, approved_by, reason,'
            ' override',
            {
                **approval.model_dump(),
                'org': org_id,
                'project': project_id,
                'since': since,
            },
        )
        stored = await cursor.fetchone()
        if stored is None:
            await cursor.execute(
                'SELECT environment, sha, team, approved_by, reason,'
                ' override FROM tickets.deploy_approvals WHERE'
                ' project_id = %s AND environment = %s AND sha = %s'
                ' AND team = %s AND created_at >= %s',
                (*key, since),
            )
            stored = await cursor.fetchone()
        return typing.cast('DeployApproval', stored)


async def assert_approved(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    environment: str,
    refs: list[str],
    *,
    new_tag: str | None = None,
) -> str | None:
    """Raise 409 ``deploy_approval_required`` when the environment needs
    an approval and the commit has none. A ref that does not name one
    commit is refused: the check fails closed. Returns the sha that it
    checked, or ``None`` when the environment needs no approval."""
    team = await team_of(db, org_slug, environment)
    if team is None:
        return None
    sha = await release_periods.one_commit(project_id, refs, new_tag)
    if sha and await _approved(
        db, org_slug, project_id, environment, team, [sha]
    ):
        return sha
    _refuse(environment, team.slug, sha)


async def assert_build_can_ship(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    environment: str,
    *,
    approved: str,
    tagged_sha: str | None,
    compare: abc.Callable[
        [str, str], abc.Awaitable[plugin_base.CompareResult | None]
    ],
) -> None:
    """Check a promote again when its build tagged a commit. An approval
    of ``approved`` covers a tagged commit that is exactly one commit on
    top of it, as for a release period. A failed compare refuses."""
    team = await team_of(db, org_slug, environment)
    if team is None:
        return
    if not tagged_sha:
        _refuse(environment, team.slug, None)
    sha = await release_periods.resolve_sha(project_id, approved)
    shas = await _approved(
        db,
        org_slug,
        project_id,
        environment,
        team,
        [tagged_sha, sha or tagged_sha],
    )
    if tagged_sha in shas:
        return
    if sha in shas and release_periods.one_commit_on_top(
        await compare(sha, tagged_sha)
    ):
        return
    _refuse(environment, team.slug, tagged_sha)


def _refuse(environment: str, team: str, sha: str | None) -> typing.NoReturn:
    raise fastapi.HTTPException(
        status_code=409,
        detail={
            'error': ERROR,
            'message': (
                f'Each deploy to {environment!r} needs an approval of a '
                f'member of the team {team!r}.'
                + ('' if sha else ' Imbi does not know this commit yet.')
            ),
            'environment': environment,
            'team': team,
            'sha': sha,
        },
    )
