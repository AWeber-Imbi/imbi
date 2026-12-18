"""Environment management endpoints."""

import datetime
import logging
import typing

import fastapi
import psycopg
import pydantic

from imbi.api import deploy_approvals, release_periods
from imbi.api.auth import permissions
from imbi.api.endpoints import plugin_edges as _plugin_edges
from imbi.api.endpoints._helpers import conflict_on_unique_violation
from imbi.api.graph_sql import props_template, set_clause
from imbi.api.relationships import relationship_link
from imbi.common import blueprints, graph, models
from imbi.common import patch as json_patch

LOGGER = logging.getLogger(__name__)

environments_router = fastapi.APIRouter(tags=['Environments'])


def _environment_relationships(
    request: fastapi.Request,
    org_slug: str,
    env_slug: str,
    project_count: int,
) -> dict[str, models.RelationshipLink]:
    projects_url = request.app.url_path_for('list_projects', org_slug=org_slug)
    return {
        'projects': relationship_link(
            f'{projects_url}?environment={env_slug}',
            project_count,
        ),
    }


async def _assert_team(
    db: graph.Pool,
    org_slug: str,
    team: str,
    conn: psycopg.AsyncConnection[typing.Any] | None,
) -> None:
    """The Approval Team must be a team of the organization."""
    if not await deploy_approvals.team_exists(db, org_slug, team, conn):
        raise fastapi.HTTPException(
            status_code=400, detail=f'No team {team!r} in this organization'
        )


def _person_sets_approval(auth: permissions.AuthContext) -> None:
    """Only a person can change who approves each deploy (J24)."""
    if auth.user is None or auth.user.is_service_account:
        raise fastapi.HTTPException(
            status_code=403,
            detail='Only a person can change the approval team',
        )


@environments_router.post('/', status_code=201)
async def create_environment(
    org_slug: str,
    data: dict[str, typing.Any],
    request: fastapi.Request,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('environment:create'),
        ),
    ],
) -> dict[str, typing.Any]:
    """Create a new environment linked to an organization.

    Parameters:
        org_slug: Organization slug from URL path.
        data: Environment data including base fields.

    Returns:
        The created environment.

    Raises:
        400: Invalid data
        404: Organization not found
        409: Environment with slug already exists

    """
    payload = dict(data)
    payload.pop('organization_slug', None)
    payload.pop('organization', None)
    payload.pop('approval_team_since', None)  # Only Imbi sets it.
    team = payload.get('approval_team')
    if team:
        _person_sets_approval(auth)
        payload['approval_team_since'] = await deploy_approvals.database_now(
            db
        )

    dynamic_model = await blueprints.get_model(
        db,
        models.Environment,
    )

    try:
        environment = dynamic_model(
            organization=models.Organization(
                name='',
                slug=org_slug,
            ),
            **payload,
        )
    except pydantic.ValidationError as e:
        LOGGER.warning(
            'Validation error creating environment: %s',
            e,
        )
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Validation error: {e.errors()}',
        ) from e

    now = datetime.datetime.now(datetime.UTC)
    environment.created_at = now
    environment.updated_at = now
    props = environment.model_dump(
        mode='json',
        exclude={'organization'},
    )

    create_tpl = props_template(props)
    query = (
        f'MATCH (o:Organization {{{{slug: {{org_slug}}}}}})'
        f' CREATE (e:Environment {create_tpl})'
        f' SET e.org_id = o.id'
        f' CREATE (e)-[:BELONGS_TO]->(o)'
        f' RETURN e, o'
    )
    params = {**props, 'org_slug': org_slug}
    with conflict_on_unique_violation(
        f'Environment with slug {props["slug"]!r} already exists',
    ):
        async with deploy_approvals.team_lock(db, org_slug, team) as conn:
            if team:
                await _assert_team(db, org_slug, team, conn)
            records = await db.execute(
                query, params, columns=['e', 'o'], conn=conn
            )

    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(f'Organization with slug {org_slug!r} not found'),
        )

    env_props: dict[str, typing.Any] = graph.parse_agtype(records[0]['e'])
    org_props = graph.parse_agtype(records[0]['o'])
    env_props['organization'] = org_props
    env_props['relationships'] = _environment_relationships(
        request, org_slug, env_props['slug'], 0
    )
    return env_props


@environments_router.get('/')
async def list_environments(
    org_slug: str,
    request: fastapi.Request,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('environment:read'),
        ),
    ],
) -> list[dict[str, typing.Any]]:
    """List all environments in an organization.

    Parameters:
        org_slug: Organization slug from URL path.

    Returns:
        Environments ordered by sort_order then name, each including
        their organization and relationships.

    """
    query = """
    MATCH (e:Environment)
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    OPTIONAL MATCH (p:Project)-[:DEPLOYED_IN]->(e)
    WITH e, o, count(DISTINCT p) AS project_count
    RETURN e, o, project_count
    ORDER BY coalesce(e.sort_order, 0), e.name
    """
    environments: list[dict[str, typing.Any]] = []
    records = await db.execute(
        query,
        {'org_slug': org_slug},
        columns=['e', 'o', 'project_count'],
    )
    for record in records:
        env = graph.parse_agtype(record['e'])
        org = graph.parse_agtype(record['o'])
        env['organization'] = org
        env.setdefault('sort_order', 0)
        env.setdefault('can_deploy', True)
        env.setdefault('can_promote', False)
        env.setdefault('allow_autonomous', False)
        pc = graph.parse_agtype(record['project_count'])
        env['relationships'] = _environment_relationships(
            request, org_slug, env['slug'], pc or 0
        )
        environments.append(env)
    return environments


@environments_router.get('/{slug}')
async def get_environment(
    org_slug: str,
    slug: str,
    request: fastapi.Request,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('environment:read'),
        ),
    ],
) -> dict[str, typing.Any]:
    """Get an environment by slug.

    Parameters:
        org_slug: Organization slug from URL path.
        slug: Environment slug identifier.

    Returns:
        Environment with organization and relationships.

    Raises:
        404: Environment not found

    """
    query = """
    MATCH (e:Environment {{slug: {slug}}})
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    OPTIONAL MATCH (p:Project)-[:DEPLOYED_IN]->(e)
    WITH e, o, count(DISTINCT p) AS project_count
    RETURN e, o, project_count
    """
    records = await db.execute(
        query,
        {'slug': slug, 'org_slug': org_slug},
        columns=['e', 'o', 'project_count'],
    )

    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(f'Environment with slug {slug!r} not found'),
        )

    env: dict[str, typing.Any] = graph.parse_agtype(records[0]['e'])
    org = graph.parse_agtype(records[0]['o'])
    env['organization'] = org
    env.setdefault('sort_order', 0)
    env.setdefault('can_deploy', True)
    env.setdefault('can_promote', False)
    env.setdefault('terminal', False)
    env.setdefault('allow_autonomous', False)
    pc = graph.parse_agtype(records[0]['project_count'])
    env['relationships'] = _environment_relationships(
        request, org_slug, env['slug'], pc or 0
    )
    return env


async def _persist_environment(
    original_slug: str,
    org_slug: str,
    env_model: type,
    existing_org: dict[str, typing.Any],
    payload: dict[str, typing.Any],
    existing_created_at: str | None,
    request: fastapi.Request,
    db: graph.Pool,
    *,
    expected_team: str | None = None,
    expected_since: str | None = None,
    conn: psycopg.AsyncConnection[typing.Any] | None = None,
) -> dict[str, typing.Any]:
    """Validate, stamp timestamps, and persist an environment to the graph.

    Parameters:
        original_slug: Current slug to match on in Cypher.
        org_slug: Organization slug for the BELONGS_TO edge.
        env_model: Dynamic Pydantic model (from blueprints.get_model).
        existing_org: Parsed org dict from the graph (for organization
            field).
        payload: New field values (slug, name, description, etc.).
        existing_created_at: ISO string from existing node or None.
        db: Graph database connection.

    Returns:
        Updated environment dict with organization and relationships.

    Raises:
        HTTPException 400: Validation error.
        HTTPException 404: Environment not found.
        HTTPException 409: Slug conflict.

    """
    try:
        environment = env_model(
            organization=existing_org,
            **payload,
        )
    except pydantic.ValidationError as e:
        LOGGER.warning(
            'Validation error persisting environment: %s',
            e,
        )
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Validation error: {e.errors()}',
        ) from e

    environment.created_at = (
        datetime.datetime.fromisoformat(existing_created_at)
        if existing_created_at
        else datetime.datetime.now(datetime.UTC)
    )
    environment.updated_at = datetime.datetime.now(datetime.UTC)
    props = environment.model_dump(
        mode='json',
        exclude={'organization'},
    )

    set_stmt = set_clause('e', props)
    update_query = (
        f'MATCH (e:Environment {{{{slug: {{slug}}}}}})'
        f' -[:BELONGS_TO]->(o:Organization'
        f' {{{{slug: {{org_slug}}}}}})'
        # A change of the team since the read is not overwritten.
        f" WHERE coalesce(e.approval_team, '') = {{expected_team}}"
        f" AND coalesce(e.approval_team_since, '') = {{expected_since}}"
        f' {set_stmt}'
        f' WITH e, o'
        f' OPTIONAL MATCH (p:Project)-[:DEPLOYED_IN]->(e)'
        f' WITH e, o, count(DISTINCT p) AS project_count'
        f' RETURN e, o, project_count'
    )
    params = {
        **props,
        'slug': original_slug,
        'org_slug': org_slug,
        'expected_team': expected_team or '',
        'expected_since': expected_since or '',
    }
    with conflict_on_unique_violation(
        f'Environment with slug'
        f' {payload.get("slug", original_slug)!r}'
        f' already exists',
    ):
        updated = await db.execute(
            update_query,
            params,
            columns=['e', 'o', 'project_count'],
            conn=conn,
        )

    if not updated:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(f'Environment with slug {original_slug!r} not found'),
        )

    env: dict[str, typing.Any] = graph.parse_agtype(updated[0]['e'])
    org = graph.parse_agtype(updated[0]['o'])
    env['organization'] = org
    env.setdefault('sort_order', 0)
    env.setdefault('can_deploy', True)
    env.setdefault('can_promote', False)
    env.setdefault('terminal', False)
    env.setdefault('allow_autonomous', False)
    pc = graph.parse_agtype(updated[0]['project_count'])
    env['relationships'] = _environment_relationships(
        request, org_slug, env['slug'], pc or 0
    )
    return env


@environments_router.patch('/{slug}')
async def patch_environment(
    org_slug: str,
    slug: str,
    operations: list[json_patch.PatchOperation],
    request: fastapi.Request,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('environment:update'),
        ),
    ],
) -> dict[str, typing.Any]:
    """Partially update an environment using JSON Patch (RFC 6902).

    Parameters:
        org_slug: Organization slug from URL path.
        slug: Environment slug from URL.
        operations: JSON Patch operations.

    Returns:
        The updated environment.

    Raises:
        400: Invalid patch, read-only path, or validation error.
        404: Environment not found.
        409: Slug conflict, or a rename of an environment that an
            active or upcoming release period names.
        422: Patch test operation failed.

    """
    dynamic_model = await blueprints.get_model(
        db,
        models.Environment,
    )

    fetch_query = """
    MATCH (e:Environment {{slug: {slug}}})
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    RETURN e, o
    """
    records = await db.execute(
        fetch_query,
        {'slug': slug, 'org_slug': org_slug},
        columns=['e', 'o'],
    )
    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(f'Environment with slug {slug!r} not found'),
        )
    existing = graph.parse_agtype(records[0]['e'])
    existing_org = graph.parse_agtype(records[0]['o'])

    current = dict(existing)
    current.pop('created_at', None)
    current.pop('updated_at', None)
    current.pop('organization', None)
    current.setdefault('sort_order', 0)
    current.setdefault('can_deploy', True)
    current.setdefault('can_promote', False)
    current.setdefault('terminal', False)
    current.setdefault('allow_autonomous', False)

    patched = json_patch.apply_patch(current, operations)
    # Only Imbi sets the time. A new team, or a new slug for an
    # environment with a team, needs a person and new approvals.
    patched['approval_team_since'] = existing.get('approval_team_since')
    changed = patched.get('approval_team') != existing.get(
        'approval_team'
    ) or bool(
        existing.get('approval_team') and patched.get('slug', slug) != slug
    )
    if changed:
        _person_sets_approval(auth)
        patched['approval_team_since'] = (
            await deploy_approvals.database_now(db)
        ).isoformat()
    patched.pop('organization_slug', None)
    patched.pop('organization', None)
    if 'slug' not in patched:
        patched['slug'] = slug
    if patched['slug'] != slug:
        # A release period names its environments by slug.
        org = await release_periods.load(db, org_slug)
        held = [
            p.name
            for p in org.periods
            if slug in p.environments and org.state(p) != 'past'
        ]
        if held:
            raise fastapi.HTTPException(
                status_code=409,
                detail=(
                    f'Release periods {", ".join(held)} name environment '
                    f'{slug!r}; change their environments first'
                ),
            )

    # Only a new team, or a new slug, is checked, under the lock of the
    # team. An unchanged team needs no lock.
    team = patched.get('approval_team') if changed else None
    async with deploy_approvals.team_lock(db, org_slug, team) as conn:
        if team:
            await _assert_team(db, org_slug, team, conn)
        return await _persist_environment(
            slug,
            org_slug,
            dynamic_model,
            existing_org,
            patched,
            existing.get('created_at'),
            request,
            db,
            expected_team=existing.get('approval_team'),
            expected_since=existing.get('approval_team_since'),
            conn=conn,
        )


@environments_router.delete('/{slug}', status_code=204)
async def delete_environment(
    org_slug: str,
    slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('environment:delete'),
        ),
    ],
) -> None:
    """Delete an environment.

    Parameters:
        org_slug: Organization slug from URL path.
        slug: Environment slug to delete.

    Raises:
        404: Environment not found

    """
    team = await deploy_approvals.team_of(db, org_slug, slug)
    if team:
        # A new environment with the slug would need no approval.
        _person_sets_approval(auth)
    query = """
    MATCH (e:Environment {{slug: {slug}}})
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    WHERE coalesce(e.approval_team, '') = {team}
    DETACH DELETE e
    RETURN e
    """
    records = await db.execute(
        query,
        {'slug': slug, 'org_slug': org_slug, 'team': team or ''},
    )

    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(f'Environment with slug {slug!r} not found'),
        )


_ENV_ANCHOR_MATCH: typing.LiteralString = (
    'MATCH (a:Environment {{slug: {anchor_slug}}})'
    '-[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})'
)


def _env_anchor_params(org_slug: str, slug: str) -> dict[str, typing.Any]:
    return {'anchor_slug': slug, 'org_slug': org_slug}


@environments_router.get('/{slug}/edges/{rel_type}')
async def list_environment_edges(
    org_slug: str,
    slug: str,
    rel_type: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('environment:read')),
    ],
) -> list[_plugin_edges.EdgeResponse]:
    """List edges of ``rel_type`` from this environment."""
    _ = auth
    return await _plugin_edges.list_anchor_edges(
        db=db,
        anchor_label='Environment',
        anchor_match=_ENV_ANCHOR_MATCH,
        anchor_params=_env_anchor_params(org_slug, slug),
        rel_type=rel_type,
    )


@environments_router.put('/{slug}/edges/{rel_type}')
async def set_environment_edge(
    org_slug: str,
    slug: str,
    rel_type: str,
    body: _plugin_edges.EdgePutBody,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('environment:update')),
    ],
) -> _plugin_edges.EdgeResponse:
    """Replace this environment's edge of ``rel_type``."""
    _ = auth
    return await _plugin_edges.put_anchor_edge(
        db=db,
        anchor_label='Environment',
        anchor_match=_ENV_ANCHOR_MATCH,
        anchor_params=_env_anchor_params(org_slug, slug),
        rel_type=rel_type,
        body=body,
        org_slug=org_slug,
    )


@environments_router.delete('/{slug}/edges/{rel_type}', status_code=204)
async def delete_environment_edge(
    org_slug: str,
    slug: str,
    rel_type: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('environment:update')),
    ],
) -> fastapi.Response:
    """Remove every edge of ``rel_type`` from this environment."""
    _ = auth
    await _plugin_edges.delete_anchor_edge(
        db=db,
        anchor_label='Environment',
        anchor_match=_ENV_ANCHOR_MATCH,
        anchor_params=_env_anchor_params(org_slug, slug),
        rel_type=rel_type,
    )
    return fastapi.Response(status_code=204)
