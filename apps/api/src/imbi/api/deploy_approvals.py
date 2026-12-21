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
from imbi.api.auth import permissions
from imbi.common import graph
from imbi.common.plugins import base as plugin_base

ERROR = 'deploy_approval_required'
_EPOCH = datetime.datetime.min.replace(tzinfo=datetime.UTC)
_NEVER = datetime.datetime.max.replace(tzinfo=datetime.UTC)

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
MATCH (u:User)-[m:MEMBER_OF]->(t:Team {{slug: {team}}})
      -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
WHERE u.email IN {emails}
RETURN u.email AS email, m.since AS since
"""

_APPROVAL: typing.LiteralString = (
    'SELECT environment, sha, team, approved_by, reason, override,'
    ' created_at FROM tickets.deploy_approvals WHERE project_id = %s'
    ' AND environment = %s AND sha = %s AND team = %s'
    ' AND created_at >= %s'
)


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
    #: Whether the deploy gate counts the approval now.
    counts: bool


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
    async with (
        contextlib.nullcontext(conn) if conn else db.pool.connection()
    ) as own:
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
    db: graph.Graph,
    org_slug: str,
    environment: str,
    conn: psycopg.AsyncConnection[typing.Any] | None = None,
) -> Team | None:
    """``None``: the environment needs no approval."""
    rows = await db.execute(
        _TEAM,
        {'environment': environment, 'org_slug': org_slug},
        ['team', 'since'],
        conn=conn,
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


def is_person(auth: permissions.AuthContext) -> bool:
    return auth.user is not None and not auth.user.is_service_account


def assert_person(auth: permissions.AuthContext, detail: str) -> None:
    """Only a person can change who approves each deploy (J24)."""
    if not is_person(auth):
        raise fastapi.HTTPException(status_code=403, detail=detail)


async def members_since(
    db: graph.Graph,
    org_slug: str,
    team: str,
    emails: abc.Iterable[str],
    conn: psycopg.AsyncConnection[typing.Any] | None = None,
) -> dict[str, datetime.datetime]:
    """When each person of ``emails`` that is a member joined the team.
    A person who is not a member is not in the result. A membership with
    no time (made by a release before this one) joins at the end of
    time, so none of its approvals count until :func:`stamp_join_times`
    gives it a time."""
    emails = sorted(set(emails))
    if not emails:
        return {}
    found = await db.execute(
        _MEMBER,
        {'emails': emails, 'team': team, 'org_slug': org_slug},
        ['email', 'since'],
        conn=conn,
    )
    joined: dict[str, datetime.datetime] = {}
    for row in found:
        since = graph.parse_agtype(row['since'])
        joined[str(graph.parse_agtype(row['email']))] = (
            datetime.datetime.fromisoformat(since) if since else _NEVER
        )
    return joined


async def stamp_join_times(db: graph.Graph) -> int:
    """Give each team membership with no join time the time now. The
    approvals that were made before then by these members stop
    counting, so they approve again. Safe to run again: a membership
    with a time does not change. Returns the number of memberships."""
    since = (await database_now(db)).isoformat()
    stamped = await db.execute(
        'MATCH (:User)-[m:MEMBER_OF]->(:Team) WHERE m.since IS NULL'
        ' SET m.since = {since} RETURN m.since AS since',
        {'since': since},
        ['since'],
    )
    return len(stamped)


async def is_member(
    db: graph.Graph, org_slug: str, team: str, email: str
) -> bool:
    return email in await members_since(db, org_slug, team, [email])


async def _counting(
    db: graph.Graph,
    org_slug: str,
    team: str,
    found: list[dict[str, typing.Any]],
    conn: psycopg.AsyncConnection[typing.Any] | None = None,
) -> list[dict[str, typing.Any]]:
    """The approvals of ``found`` that count. An override counts. The
    approval of a member counts only when the person is a member now and
    was one when the approval was made, so a person who left and joined
    again needs a new approval."""
    joined = await members_since(
        db, org_slug, team, (r['approved_by'] for r in found), conn
    )
    return [
        row
        for row in found
        if row['override']
        or (
            row['approved_by'] in joined
            and row['created_at'] >= joined[row['approved_by']]
        )
    ]


async def approvals(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    environment: str | None = None,
) -> list[DeployApproval]:
    """The newest approvals of the project, at most 100, each with
    whether the deploy gate counts it now. An environment that needs no
    approval now counts none."""
    async with (
        db.pool.connection() as conn,
        conn.cursor(row_factory=rows.dict_row) as cursor,
    ):
        await cursor.execute(
            'SELECT environment, sha, team, approved_by, reason, override,'
            ' created_at FROM tickets.deploy_approvals WHERE project_id = %s'
            ' AND (%s::text IS NULL OR environment = %s)'
            ' ORDER BY created_at DESC LIMIT 100',
            (project_id, environment, environment),
        )
        found = await cursor.fetchall()
    counting: set[int] = set()
    for env in {row['environment'] for row in found}:
        team = await team_of(db, org_slug, env)
        if team is not None:
            mine = [r for r in found if r['environment'] == env]
            counting |= {
                id(r) for r in await _counting_for(db, org_slug, team, mine)
            }
    return [DeployApproval(**row, counts=id(row) in counting) for row in found]


async def _counting_for(
    db: graph.Graph,
    org_slug: str,
    team: Team,
    found: list[dict[str, typing.Any]],
    conn: psycopg.AsyncConnection[typing.Any] | None = None,
) -> list[dict[str, typing.Any]]:
    """The approvals of ``found`` that count for the environment of
    ``team``: only approvals of that team since it was set."""
    return await _counting(
        db,
        org_slug,
        team.slug,
        [
            row
            for row in found
            if row['team'] == team.slug and row['created_at'] >= team.since
        ],
        conn,
    )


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
        # Only a pre-filter: _counting_for applies the rule.
        await cursor.execute(
            'SELECT sha, team, approved_by, override, created_at'
            ' FROM tickets.deploy_approvals'
            ' WHERE project_id = %s AND environment = %s AND team = %s'
            ' AND sha = ANY(%s) AND created_at >= %s',
            (project_id, environment, team.slug, shas, team.since),
        )
        found = await cursor.fetchall()
    return {
        row['sha'] for row in await _counting_for(db, org_slug, team, found)
    }


async def approve(
    db: graph.Graph,
    org_slug: str,
    org_id: str,
    project_id: str,
    approval: DeployApproval,
    since: datetime.datetime,
) -> DeployApproval:
    """Store the approval, and return the stored approval: an approval
    of the same commit that still counts stays. An override since
    ``since`` always stays, also when another approval writes at the
    same time. ``counts`` of the result uses the rule of the gate, so
    an approver who left the team before the write gets ``False``."""
    team = Team(approval.team, since)
    key = (
        project_id,
        approval.environment,
        approval.sha,
        approval.team,
        since,
    )
    async with (
        db.pool.connection() as conn,
        conn.cursor(row_factory=rows.dict_row) as cursor,
    ):
        await cursor.execute(_APPROVAL, key)
        kept = await cursor.fetchall()
        if not await _counting_for(db, org_slug, team, kept, conn):
            await cursor.execute(
                'INSERT INTO tickets.deploy_approvals AS a (organization_id,'
                ' project_id, environment, sha, team, approved_by, reason,'
                ' override) VALUES (%(org)s, %(project)s, %(environment)s,'
                ' %(sha)s, %(team)s, %(approved_by)s, %(reason)s,'
                ' %(override)s) ON CONFLICT (project_id, environment, sha,'
                ' team) DO UPDATE SET approved_by = excluded.approved_by,'
                ' reason = excluded.reason, override = excluded.override,'
                ' created_at = now()'
                ' WHERE NOT (a.override AND a.created_at >= %(since)s)',
                {
                    **approval.model_dump(),
                    'org': org_id,
                    'project': project_id,
                    'since': since,
                },
            )
            await cursor.execute(_APPROVAL, key)
            kept = await cursor.fetchall()
        # The team can change after the caller read it: count with the
        # team of now, as the gate does.
        now = await team_of(db, org_slug, approval.environment, conn)
        counts = now is not None and bool(
            await _counting_for(db, org_slug, now, kept, conn)
        )
    # The key is unique, so ``kept`` has one row.
    return DeployApproval(**kept[0], counts=counts)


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
