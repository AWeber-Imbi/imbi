"""Team management endpoints."""

import contextlib
import datetime
import logging
import re
import typing
import uuid
from collections import abc

import fastapi
import psycopg
import pydantic

from imbi.api import deploy_approvals, teams
from imbi.api.auth import organizations, permissions
from imbi.api.endpoints._helpers import conflict_on_unique_violation
from imbi.api.graph_sql import props_template, set_clause
from imbi.api.relationships import relationship_link
from imbi.api.tickets import prefixes, reviews
from imbi.common import blueprints, graph, models, relational
from imbi.common import patch as json_patch
from imbi.common.workflows.registry import slack as slack_step

LOGGER = logging.getLogger(__name__)

teams_router = fastapi.APIRouter(tags=['Teams'])

#: A channel name, as Slack permits it.
_SLACK_CHANNEL_NAME = re.compile(r'#?[a-z0-9_-]{1,80}')


def _check_slack_channel(value: object) -> None:
    if value and not (
        isinstance(value, str)
        and (
            slack_step.CHANNEL_ID.fullmatch(value)
            or _SLACK_CHANNEL_NAME.fullmatch(value)
        )
    ):
        raise fastapi.HTTPException(
            status_code=400,
            detail='slack_channel must be a channel ID, for example '
            'C0123456789, or a channel name',
        )


def _team_relationships(
    request: fastapi.Request,
    org_slug: str,
    slug: str,
    project_count: int,
    member_count: int,
) -> dict[str, models.RelationshipLink]:
    projects_url = request.app.url_path_for('list_projects', org_slug=org_slug)
    return {
        'projects': relationship_link(
            f'{projects_url}?team={slug}',
            project_count,
        ),
        'members': relationship_link(
            request.app.url_path_for(
                'list_team_members', org_slug=org_slug, slug=slug
            ),
            member_count,
        ),
    }


@teams_router.post('/', status_code=201)
async def create_team(
    org_slug: str,
    data: dict[str, typing.Any],
    request: fastapi.Request,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('team:create')),
    ],
) -> dict[str, typing.Any]:
    """Create a new team linked to an organization.

    Parameters:
        org_slug: Organization slug from URL path.
        data: Team data including base fields.

    Returns:
        The created team.

    Raises:
        400: Invalid data
        404: Organization not found
        409: Team with slug already exists

    """
    dynamic_model = await blueprints.get_model(db, models.Team)

    # Defensive copy: remove organization fields to prevent
    # duplicate keyword arguments when unpacking into model
    payload = dict(data)
    payload.pop('organization_slug', None)
    payload.pop('organization', None)
    _check_slack_channel(payload.get('slack_channel'))

    # Validate team fields (without organization relationship)
    try:
        team = dynamic_model(
            organization=models.Organization(
                name='',
                slug=org_slug,
            ),
            **payload,
        )
    except pydantic.ValidationError as e:
        LOGGER.warning('Validation error creating team: %s', e)
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Validation error: {e.errors()}',
        ) from e

    # Build property SET clause from model fields (exclude
    # relationship fields)
    now = datetime.datetime.now(datetime.UTC)
    team.created_at = now
    team.updated_at = now
    props = team.model_dump(
        mode='json',
        exclude={'organization'},
    )

    create_tpl = props_template(props)
    query = (
        f'MATCH (o:Organization {{{{slug: {{org_slug}}}}}})'
        f' CREATE (t:Team {create_tpl})'
        f' SET t.org_id = o.id'
        f' CREATE (t)-[:BELONGS_TO]->(o)'
        f' RETURN t, o'
    )
    params = {**props, 'org_slug': org_slug}
    with conflict_on_unique_violation(
        f'Team with slug {props["slug"]!r} already exists',
    ):
        records = await db.execute(
            query,
            params,
            columns=['t', 'o'],
        )

    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(f'Organization with slug {org_slug!r} not found'),
        )

    team_props: dict[str, typing.Any] = graph.parse_agtype(records[0]['t'])
    org_props = graph.parse_agtype(records[0]['o'])
    team_props['organization'] = org_props
    slug = team_props['slug']
    team_props['relationships'] = _team_relationships(
        request, org_slug, slug, 0, 0
    )
    return team_props


@teams_router.get('/')
async def list_teams(
    org_slug: str,
    request: fastapi.Request,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('team:read')),
    ],
) -> list[dict[str, typing.Any]]:
    """List all teams in an organization.

    Parameters:
        org_slug: Organization slug from URL path.

    Returns:
        Teams ordered by name, each including their
        organization and relationships.

    """
    query = """
    MATCH (t:Team)-[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    OPTIONAL MATCH (p:Project)-[:OWNED_BY]->(t)
    OPTIONAL MATCH (u:User)-[:MEMBER_OF]->(t)
    WITH t, o, count(DISTINCT p) AS project_count,
                count(DISTINCT u) AS member_count
    RETURN t, o, project_count, member_count
    ORDER BY t.name
    """
    teams: list[dict[str, typing.Any]] = []
    records = await db.execute(
        query,
        {'org_slug': org_slug},
        columns=['t', 'o', 'project_count', 'member_count'],
    )
    for record in records:
        team = graph.parse_agtype(record['t'])
        org = graph.parse_agtype(record['o'])
        team['organization'] = org
        pc = graph.parse_agtype(record['project_count'])
        mc = graph.parse_agtype(record['member_count'])
        slug = team['slug']
        team['relationships'] = _team_relationships(
            request, org_slug, slug, pc or 0, mc or 0
        )
        teams.append(team)
    return teams


@teams_router.get('/{slug}', name='get_team')
async def get_team(
    org_slug: str,
    slug: str,
    request: fastapi.Request,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('team:read')),
    ],
) -> dict[str, typing.Any]:
    """Get a team by slug.

    Parameters:
        org_slug: Organization slug from URL path.
        slug: Team slug identifier.

    Returns:
        Team with organization and relationships.

    Raises:
        404: Team not found

    """
    query = """
    MATCH (t:Team {{slug: {slug}}})
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    OPTIONAL MATCH (p:Project)-[:OWNED_BY]->(t)
    OPTIONAL MATCH (u:User)-[:MEMBER_OF]->(t)
    WITH t, o, count(DISTINCT p) AS project_count,
                count(DISTINCT u) AS member_count
    RETURN t, o, project_count, member_count
    """
    records = await db.execute(
        query,
        {'slug': slug, 'org_slug': org_slug},
        columns=['t', 'o', 'project_count', 'member_count'],
    )

    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Team with slug {slug!r} not found',
        )

    team: dict[str, typing.Any] = graph.parse_agtype(records[0]['t'])
    org = graph.parse_agtype(records[0]['o'])
    team['organization'] = org
    pc = graph.parse_agtype(records[0]['project_count'])
    mc = graph.parse_agtype(records[0]['member_count'])
    team['relationships'] = _team_relationships(
        request, org_slug, slug, pc or 0, mc or 0
    )
    return team


async def _persist_team(
    original_slug: str,
    org_slug: str,
    team_model: type,
    existing_org: dict[str, typing.Any],
    payload: dict[str, typing.Any],
    existing_created_at: str | None,
    request: fastapi.Request,
    db: graph.Pool,
    conn: psycopg.AsyncConnection[typing.Any] | None = None,
) -> dict[str, typing.Any]:
    """Validate, stamp timestamps, and persist a team to the graph.

    Parameters:
        original_slug: Current slug to match on in Cypher.
        org_slug: Organization slug for the BELONGS_TO edge.
        team_model: Dynamic Pydantic model (from blueprints.get_model).
        existing_org: Parsed org dict from the graph (for organization
            field).
        payload: New field values (slug, name, description, etc.).
        existing_created_at: ISO string from existing node or None.
        db: Graph database connection.

    Returns:
        Updated team dict with organization and relationships.

    Raises:
        HTTPException 400: Validation error.
        HTTPException 404: Team not found.
        HTTPException 409: Slug conflict.

    """
    try:
        team = team_model(
            organization=existing_org,
            **payload,
        )
    except pydantic.ValidationError as e:
        LOGGER.warning('Validation error persisting team: %s', e)
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Validation error: {e.errors()}',
        ) from e

    team.created_at = (
        datetime.datetime.fromisoformat(existing_created_at)
        if existing_created_at
        else datetime.datetime.now(datetime.UTC)
    )
    team.updated_at = datetime.datetime.now(datetime.UTC)
    props = team.model_dump(mode='json', exclude={'organization'})

    set_stmt = set_clause('t', props)
    update_query = (
        f'MATCH (t:Team {{{{slug: {{slug}}}}}})'
        f' -[:BELONGS_TO]->(o:Organization {{{{slug: {{org_slug}}}}}})'
        f' {set_stmt}'
        f' WITH t, o'
        f' OPTIONAL MATCH (p:Project)-[:OWNED_BY]->(t)'
        f' OPTIONAL MATCH (u:User)-[:MEMBER_OF]->(t)'
        f' WITH t, o, count(DISTINCT p) AS project_count,'
        f' count(DISTINCT u) AS member_count'
        f' RETURN t, o, project_count, member_count'
    )
    params = {**props, 'slug': original_slug, 'org_slug': org_slug}
    with conflict_on_unique_violation(
        f'Team with slug'
        f' {payload.get("slug", original_slug)!r}'
        f' already exists',
    ):
        updated = await db.execute(
            update_query,
            params,
            columns=['t', 'o', 'project_count', 'member_count'],
            conn=conn,
        )

    if not updated:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Team with slug {original_slug!r} not found',
        )

    team_data: dict[str, typing.Any] = graph.parse_agtype(updated[0]['t'])
    org_data = graph.parse_agtype(updated[0]['o'])
    team_data['organization'] = org_data
    pc = graph.parse_agtype(updated[0]['project_count'])
    mc = graph.parse_agtype(updated[0]['member_count'])
    slug = team_data['slug']
    team_data['relationships'] = _team_relationships(
        request, org_slug, slug, pc or 0, mc or 0
    )
    return team_data


async def _assert_approves_nothing(
    db: graph.Pool,
    org_slug: str,
    slug: str,
    action: str,
    conn: psycopg.AsyncConnection[typing.Any] | None,
) -> None:
    """Refuse to rename or delete a team that approves deploys: a team
    made later with the old slug would get the right to approve."""
    environments = await deploy_approvals.environments_of(
        db, org_slug, slug, conn
    )
    if environments:
        raise fastapi.HTTPException(
            status_code=409,
            detail=(
                f'Cannot {action} the team {slug!r}: it approves each '
                f'deploy to {", ".join(environments)}. Set another '
                'Approval Team on these environments first.'
            ),
        )


_NOT_YET = '9999-12-31T00:00:00+00:00'

_MEMBERSHIP: typing.LiteralString = (
    'MATCH (:User {{email: {email}}})-[m:MEMBER_OF]->(:Team {{slug: {slug}}})'
    '-[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})'
)


async def _set_join_time(db: graph.Pool, params: dict[str, str]) -> None:
    """Set the join time of a membership that does not have one yet.

    The request first marks the membership with its own token, and then
    reads the time, after the mark commits. An approval that started
    before then, while the person was not a member, was made before the
    join time and does not count. The time goes only to the membership
    with the token: a membership made again after this request marked
    the old one keeps its own time. A retry finishes a membership that a
    request before it did not finish."""
    token = uuid.uuid4().hex
    marked = await db.execute(
        _MEMBERSHIP + ' WHERE m.since = {not_yet} SET m.pending = {token}'
        ' RETURN m.pending AS pending',
        params | {'not_yet': _NOT_YET, 'token': token},
        ['pending'],
    )
    if not marked:
        return
    since = await deploy_approvals.database_now(db)
    await db.execute(
        _MEMBERSHIP + ' WHERE m.pending = {token}'
        ' SET m.since = {since} REMOVE m.pending RETURN m.since AS since',
        params | {'token': token, 'since': since.isoformat()},
        ['since'],
    )


@contextlib.asynccontextmanager
async def _member_change(
    db: graph.Pool,
    org_slug: str,
    slug: str,
    auth: permissions.AuthContext,
) -> abc.AsyncGenerator[psycopg.AsyncConnection[typing.Any] | None]:
    """Only a person can change the members of a team that approves
    deploys, because its members can approve. Only a service account can
    be refused, so only it takes the lock of the team. Yields the
    connection for the change."""
    person = deploy_approvals.is_person(auth)
    async with deploy_approvals.team_lock(
        db, org_slug, None if person else slug
    ) as conn:
        if not person and await deploy_approvals.environments_of(
            db, org_slug, slug, conn
        ):
            deploy_approvals.assert_person(
                auth,
                f'Only a person can change the members of {slug!r}: it '
                'approves deploys',
            )
        yield conn


@teams_router.patch('/{slug}')
async def patch_team(
    org_slug: str,
    slug: str,
    operations: list[json_patch.PatchOperation],
    request: fastapi.Request,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('team:update')),
    ],
) -> dict[str, typing.Any]:
    """Partially update a team using JSON Patch (RFC 6902).

    Parameters:
        org_slug: Organization slug from URL path.
        slug: Team slug from URL.
        operations: JSON Patch operations.

    Returns:
        The updated team.

    Raises:
        400: Invalid patch, read-only path, or validation error.
        404: Team not found.
        409: Slug conflict, or a rename of a team that approves
            deploys.
        422: Patch test operation failed.

    """
    dynamic_model = await blueprints.get_model(db, models.Team)

    fetch_query = """
    MATCH (t:Team {{slug: {slug}}})
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    RETURN t, o
    """
    records = await db.execute(
        fetch_query,
        {'slug': slug, 'org_slug': org_slug},
        columns=['t', 'o'],
    )
    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Team with slug {slug!r} not found',
        )
    existing = graph.parse_agtype(records[0]['t'])
    existing_org = graph.parse_agtype(records[0]['o'])

    current = dict(existing)
    current.pop('created_at', None)
    current.pop('updated_at', None)
    current.pop('organization', None)

    patched = json_patch.apply_patch(current, operations)
    patched.pop('organization_slug', None)
    patched.pop('organization', None)
    if 'slug' not in patched:
        patched['slug'] = slug
    renamed = patched['slug'] != slug
    # Only a change is checked: a stored value must not block other edits.
    # The form removes a leading ``#``, which is not a change.
    channel = patched.get('slack_channel')
    stored = str(existing.get('slack_channel') or '')
    if not stored or str(channel or '').removeprefix('#') != (
        stored.removeprefix('#')
    ):
        _check_slack_channel(channel)
    async with deploy_approvals.team_lock(
        db, org_slug, slug if renamed else None
    ) as conn:
        if renamed:
            await _assert_approves_nothing(db, org_slug, slug, 'rename', conn)
        return await _persist_team(
            slug,
            org_slug,
            dynamic_model,
            existing_org,
            patched,
            existing.get('created_at'),
            request,
            db,
            conn,
        )


@teams_router.delete('/{slug}', status_code=204)
async def delete_team(
    org_slug: str,
    slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('team:delete')),
    ],
) -> None:
    """Delete a team.

    Parameters:
        org_slug: Organization slug from URL path.
        slug: Team slug to delete.

    Raises:
        404: Team not found
        409: The team approves deploys.

    """
    query = """
    MATCH (t:Team {{slug: {slug}}})
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    WITH t, o, t.id AS id
    DETACH DELETE t
    RETURN id, o.id AS org_id
    """
    async with deploy_approvals.team_lock(db, org_slug, slug) as conn:
        await _assert_approves_nothing(db, org_slug, slug, 'delete', conn)
        records = await db.execute(
            query,
            {'slug': slug, 'org_slug': org_slug},
            ['id', 'org_id'],
            conn=conn,
        )
        if not records:
            raise fastapi.HTTPException(
                status_code=404,
                detail=f'Team with slug {slug!r} not found',
            )
        team_id, org_id = (
            str(graph.parse_agtype(records[0][k])) for k in ('id', 'org_id')
        )
        # In the same transaction: a limit row with no team would hold
        # back work.
        await reviews.delete(conn, org_id, team_id)
    # A key that tickets use stays, so that no id is given again.
    with contextlib.suppress(prefixes.KeyLocked):
        async with db.pool.connection() as conn, conn.transaction():
            await prefixes.claim(conn, org_id, None, team_id=team_id)


class TeamKeySet(pydantic.BaseModel):
    key: prefixes.Key | None = pydantic.Field(
        description='``null``: the team has no key, and its tickets get '
        'another prefix.'
    )


@contextlib.contextmanager
def key_conflicts(key: str | None) -> abc.Generator[None]:
    """Raise 409 when the key is in use, or tickets use the old key."""
    with conflict_on_unique_violation(
        f'The key {key} is in use in the organization'
    ):
        try:
            yield
        except prefixes.KeyLocked as e:
            raise fastapi.HTTPException(
                status_code=409,
                detail=f'Tickets use the key {e}, so it cannot change',
            ) from e


async def _team_id(
    db: graph.Graph,
    org_id: str,
    slug: str,
    conn: psycopg.AsyncConnection[typing.Any] | None = None,
) -> str:
    found = await teams.ids_by_slug(db, org_id, [slug], conn)
    if slug not in found:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Team with slug {slug!r} not found'
        )
    return found[slug]


@teams_router.get('/{slug}/key')
async def get_team_key(
    org_id: organizations.MemberOrgId,
    slug: str,
    db: graph.Pool,
    _: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('team:read')),
    ],
) -> prefixes.TeamKey:
    """Return the key of a team, the prefix of the ids of its tickets.

    Raises:
        404: No such team.

    """
    team_id = await _team_id(db, org_id, slug)
    async with db.pool.connection() as conn:
        return await prefixes.of_team(conn, org_id, team_id)


@teams_router.put('/{slug}/key')
async def set_team_key(
    org_id: organizations.MemberOrgId,
    slug: str,
    data: TeamKeySet,
    db: graph.Pool,
    _: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('team:update')),
    ],
) -> prefixes.TeamKey:
    """Set the key of a team. The tickets that it has keep their ids.

    Raises:
        404: No such team.
        409: An initiative or another team has the key, or tickets use
            the key that the team has.

    """
    team_id = await _team_id(db, org_id, slug)
    with key_conflicts(data.key):
        async with db.pool.connection() as conn, conn.transaction():
            await relational.lock_organization_shared(conn, org_id)
            await prefixes.claim(conn, org_id, data.key, team_id=team_id)
            return await prefixes.of_team(conn, org_id, team_id)


class TeamReviewLimit(pydantic.BaseModel):
    """The review limit of a team (PRD G7)."""

    review_limit: int | None = pydantic.Field(
        ge=0,
        le=1000,
        description='When this many tickets of the team wait for a review, '
        'new agent work of the team waits. ``null``: no limit.',
    )


class TeamReviewQueue(TeamReviewLimit):
    waiting: int = pydantic.Field(
        description='The tickets of the team that wait for a review now.'
    )


@teams_router.get('/{slug}/review-limit')
async def get_team_review_limit(
    org_id: organizations.MemberOrgId,
    slug: str,
    db: graph.Pool,
    _: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('team:read')),
    ],
) -> TeamReviewQueue:
    """Return the review limit of a team, and its review queue now.

    Raises:
        404: No such team.

    """
    team_id = await _team_id(db, org_id, slug)
    async with db.pool.connection() as conn:
        return TeamReviewQueue.model_validate(
            await reviews.read(conn, org_id, team_id)
        )


@teams_router.put('/{slug}/review-limit')
async def set_team_review_limit(
    org_id: organizations.MemberOrgId,
    org_slug: str,
    slug: str,
    data: TeamReviewLimit,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('team:update')),
    ],
) -> TeamReviewQueue:
    """Set the review limit of a team. New agent work of the team waits
    while its review queue is full; work that started goes on.

    Raises:
        404: No such team.

    """
    # The lock of delete_team: no limit for a team that is deleted.
    async with deploy_approvals.team_lock(db, org_slug, slug) as conn:
        # On the lock's connection: a second one could wait on a full
        # pool while this one holds the lock.
        team_id = await _team_id(db, org_id, slug, conn)
        return TeamReviewQueue.model_validate(
            await reviews.write(
                conn, org_id, team_id, data.review_limit, auth.principal_name
            )
        )


@teams_router.get('/{slug}/members', name='list_team_members')
async def list_team_members(
    org_slug: str,
    slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('team:read')),
    ],
) -> list[dict[str, typing.Any]]:
    """List members of a team.

    Parameters:
        org_slug: Organization slug from URL path.
        slug: Team slug identifier.

    Returns:
        List of members with email and display_name.

    Raises:
        404: Team not found

    """
    # First verify the team exists
    team_check = """
    MATCH (t:Team {{slug: {slug}}})
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    RETURN t
    """
    team_records = await db.execute(
        team_check,
        {'slug': slug, 'org_slug': org_slug},
    )
    if not team_records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Team with slug {slug!r} not found',
        )

    # Then fetch members
    member_query = """
    MATCH (u:User)-[:MEMBER_OF]->(t:Team {{slug: {slug}}})
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    RETURN u.email, u.display_name, u.is_active, u.is_admin
    ORDER BY u.email
    """
    records = await db.execute(
        member_query,
        {'slug': slug, 'org_slug': org_slug},
        columns=['email', 'display_name', 'is_active', 'is_admin'],
    )
    members: list[dict[str, typing.Any]] = []
    for record in records:
        email = graph.parse_agtype(record['email'])
        if email:
            members.append(
                {
                    'email': email,
                    'display_name': graph.parse_agtype(
                        record['display_name'],
                    ),
                    'is_active': graph.parse_agtype(
                        record.get('is_active', False),
                    ),
                    'is_admin': graph.parse_agtype(
                        record.get('is_admin', False),
                    ),
                }
            )
    return members


@teams_router.post('/{slug}/members', status_code=201)
async def add_team_member(
    org_slug: str,
    slug: str,
    data: dict[str, str],
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('team:update')),
    ],
) -> dict[str, str]:
    """Add a user to a team.

    Parameters:
        org_slug: Organization slug from URL path.
        slug: Team slug identifier.
        data: Must contain ``email`` of user to add.

    Returns:
        Confirmation with email and team slug.

    Raises:
        400: Missing email
        403: A service account changes a team that approves deploys.
        404: User or team not found

    """
    email = data.get('email')
    if not email:
        raise fastapi.HTTPException(
            status_code=400,
            detail='email is required',
        )
    match = """
    MATCH (u:User {{email: {email}}}),
          (t:Team {{slug: {slug}}})
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    """
    params = {'email': email, 'slug': slug, 'org_slug': org_slug}
    async with _member_change(db, org_slug, slug, auth) as conn:
        # A new membership first gets a join time in the future, so no
        # approval of the person counts. A membership that is there
        # does not change.
        await db.execute(
            match + ' WHERE NOT EXISTS((u)-[:MEMBER_OF]->(t))'
            ' CREATE (u)-[:MEMBER_OF {{since: {since}}}]->(t)'
            ' RETURN u.email AS email',
            params | {'since': _NOT_YET},
            ['email'],
            conn=conn,
        )
        records = await db.execute(
            match + ' RETURN u, t', params, columns=['u', 't'], conn=conn
        )
    if records:
        await _set_join_time(db, params)

    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(f'User {email!r} or team {slug!r} not found'),
        )
    return {'email': email, 'team': slug}


@teams_router.delete(
    '/{slug}/members/{email}',
    status_code=204,
)
async def remove_team_member(
    org_slug: str,
    slug: str,
    email: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('team:update')),
    ],
) -> None:
    """Remove a user from a team.

    Parameters:
        org_slug: Organization slug from URL path.
        slug: Team slug identifier.
        email: Email of the user to remove.

    Raises:
        403: A service account changes a team that approves deploys.
        404: Membership not found

    """
    query = """
    MATCH (u:User {{email: {email}}})-[m:MEMBER_OF]->
          (t:Team {{slug: {slug}}})
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    DELETE m
    RETURN m
    """
    async with _member_change(db, org_slug, slug, auth) as conn:
        records = await db.execute(
            query,
            {'email': email, 'slug': slug, 'org_slug': org_slug},
            columns=['m'],
            conn=conn,
        )

    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(f'Membership for {email!r} in team {slug!r} not found'),
        )
