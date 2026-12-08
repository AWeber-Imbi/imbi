"""Link definition management endpoints."""

import datetime
import json
import logging
import typing

import fastapi
import pydantic

from imbi.api import link_policy
from imbi.api.auth import permissions
from imbi.api.endpoints._helpers import (
    conflict_on_unique_violation,
    update_project_link,
)
from imbi.api.graph_sql import props_template, set_clause
from imbi.api.relationships import RelationshipSpec, build_relationships
from imbi.common import blueprints, graph, models
from imbi.common import patch as json_patch

LOGGER = logging.getLogger(__name__)

link_definitions_router = fastapi.APIRouter(
    tags=['Link Definitions'],
)


def _projects_relationship(
    project_count: int,
) -> dict[str, models.RelationshipLink]:
    """Build the ``projects`` relationship for a link definition.

    The href is intentionally empty because ``list_projects`` does not
    yet support a ``link_definition`` query filter; only the count is
    meaningful today.
    """
    return build_relationships(
        '',
        {'projects': RelationshipSpec('', project_count)},
    )


def _default_url_rules(ld: dict[str, typing.Any]) -> None:
    """Report a URL rule a stored definition predates as unrestricted."""
    for flag in link_policy.FLAGS:
        ld.setdefault(flag, getattr(link_policy.STORED_DEFAULT, flag))


class LinkDefinitionCreate(pydantic.BaseModel):
    """Request model for creating a link definition."""

    name: str
    slug: str
    description: str | None = None
    icon: pydantic.HttpUrl | str | None = None
    url_template: str | None = None
    allow_query_parameters: bool = (
        link_policy.NEW_DEFINITION.allow_query_parameters
    )
    allow_authorization: bool = link_policy.NEW_DEFINITION.allow_authorization
    require_https: bool = link_policy.NEW_DEFINITION.require_https


class OrganizationRef(pydantic.BaseModel):
    """Minimal organization reference."""

    name: str
    slug: str


class LinkDefinitionResponse(pydantic.BaseModel):
    """Response model for a link definition."""

    name: str
    slug: str
    description: str | None = None
    icon: pydantic.HttpUrl | str | None = None
    url_template: str | None = None
    allow_query_parameters: bool = (
        link_policy.STORED_DEFAULT.allow_query_parameters
    )
    allow_authorization: bool = link_policy.STORED_DEFAULT.allow_authorization
    require_https: bool = link_policy.STORED_DEFAULT.require_https
    created_at: datetime.datetime | None = None
    updated_at: datetime.datetime | None = None
    organization: OrganizationRef
    relationships: dict[str, models.RelationshipLink] | None = None


@link_definitions_router.post('/', status_code=201)
async def create_link_definition(
    org_slug: str,
    data: LinkDefinitionCreate,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission(
                'link_definition:create',
            ),
        ),
    ],
) -> dict[str, typing.Any]:
    """Create a new link definition linked to an organization.

    Parameters:
        org_slug: Organization slug from URL path.
        data: Link definition data.

    Returns:
        The created link definition.

    Raises:
        400: Invalid data
        404: Organization not found
        409: Link definition with slug already exists

    """
    payload = data.model_dump()

    try:
        link_def = models.LinkDefinition(
            organization=models.Organization(
                name='',
                slug=org_slug,
            ),
            **payload,
        )
    except pydantic.ValidationError as e:
        LOGGER.warning(
            'Validation error creating link definition: %s',
            e,
        )
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Validation error: {e.errors()}',
        ) from e

    now = datetime.datetime.now(datetime.UTC)
    link_def.created_at = now
    link_def.updated_at = now
    props = link_def.model_dump(
        mode='json',
        exclude={'organization'},
    )

    create_tpl = props_template(props)
    query = (
        f'MATCH (o:Organization {{{{slug: {{org_slug}}}}}})'
        f' CREATE (ld:LinkDefinition {create_tpl})'
        f' SET ld.org_id = o.id'
        f' CREATE (ld)-[:BELONGS_TO]->(o)'
        f' RETURN ld, o'
    )
    params = {**props, 'org_slug': org_slug}
    with conflict_on_unique_violation(
        f'Link definition with slug {props["slug"]!r} already exists',
    ):
        records = await db.execute(
            query,
            params,
            columns=['ld', 'o'],
        )

    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(f'Organization with slug {org_slug!r} not found'),
        )

    result: dict[str, typing.Any] = graph.parse_agtype(
        records[0]['ld'],
    )
    org = graph.parse_agtype(records[0]['o'])
    result['organization'] = org
    _default_url_rules(result)
    result['relationships'] = _projects_relationship(0)
    return result


@link_definitions_router.get('/')
async def list_link_definitions(
    org_slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission(
                'link_definition:read',
            ),
        ),
    ],
) -> list[dict[str, typing.Any]]:
    """List all link definitions in an organization.

    Parameters:
        org_slug: Organization slug from URL path.

    Returns:
        Link definitions ordered by name, each including
        their organization.

    """
    query = """
    MATCH (ld:LinkDefinition)
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    OPTIONAL MATCH (p:Project)-[:OWNED_BY]->(:Team)
                   -[:BELONGS_TO]->(o)
        WHERE p.links CONTAINS ('"' + ld.slug + '":')
    WITH ld, o, count(DISTINCT p) AS project_count
    RETURN ld, o, project_count
    ORDER BY ld.name
    """
    records = await db.execute(
        query,
        {'org_slug': org_slug},
        columns=['ld', 'o', 'project_count'],
    )
    results: list[dict[str, typing.Any]] = []
    for record in records:
        ld = graph.parse_agtype(record['ld'])
        org = graph.parse_agtype(record['o'])
        ld['organization'] = org
        _default_url_rules(ld)
        pc = graph.parse_agtype(record['project_count'])
        ld['relationships'] = _projects_relationship(pc or 0)
        results.append(ld)
    return results


@link_definitions_router.get('/{slug}')
async def get_link_definition(
    org_slug: str,
    slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission(
                'link_definition:read',
            ),
        ),
    ],
) -> dict[str, typing.Any]:
    """Get a link definition by slug.

    Parameters:
        org_slug: Organization slug from URL path.
        slug: Link definition slug identifier.

    Returns:
        Link definition with organization.

    Raises:
        404: Link definition not found

    """
    query = """
    MATCH (ld:LinkDefinition {{slug: {slug}}})
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    OPTIONAL MATCH (p:Project)-[:OWNED_BY]->(:Team)
                   -[:BELONGS_TO]->(o)
        WHERE p.links CONTAINS ('"' + ld.slug + '":')
    WITH ld, o, count(DISTINCT p) AS project_count
    RETURN ld, o, project_count
    """
    records = await db.execute(
        query,
        {'slug': slug, 'org_slug': org_slug},
        columns=['ld', 'o', 'project_count'],
    )

    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(f'Link definition with slug {slug!r} not found'),
        )

    result: dict[str, typing.Any] = graph.parse_agtype(
        records[0]['ld'],
    )
    org = graph.parse_agtype(records[0]['o'])
    result['organization'] = org
    _default_url_rules(result)
    pc = graph.parse_agtype(records[0]['project_count'])
    result['relationships'] = _projects_relationship(pc or 0)
    return result


async def _persist_link_definition(
    original_slug: str,
    org_slug: str,
    ld_model: type,
    existing_org: dict[str, typing.Any],
    payload: dict[str, typing.Any],
    existing_created_at: str | None,
    db: graph.Pool,
) -> dict[str, typing.Any]:
    """Validate, stamp timestamps, and persist a link definition to the graph.

    Parameters:
        original_slug: Current slug to match on in Cypher.
        org_slug: Organization slug for the BELONGS_TO edge.
        ld_model: Dynamic Pydantic model (from blueprints.get_model).
        existing_org: Parsed org dict from the graph (for organization
            field).
        payload: New field values (slug, name, description, etc.).
        existing_created_at: ISO string from existing node or None.
        db: Graph database connection.

    Returns:
        Updated link definition dict with organization and relationships.

    Raises:
        HTTPException 400: Validation error.
        HTTPException 404: Link definition not found.
        HTTPException 409: Slug conflict.

    """
    try:
        link_def = ld_model(
            organization=existing_org,
            **payload,
        )
    except pydantic.ValidationError as e:
        LOGGER.warning(
            'Validation error persisting link definition: %s',
            e,
        )
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Validation error: {e.errors()}',
        ) from e

    link_def.created_at = (
        datetime.datetime.fromisoformat(existing_created_at)
        if existing_created_at
        else datetime.datetime.now(datetime.UTC)
    )
    link_def.updated_at = datetime.datetime.now(datetime.UTC)
    props = link_def.model_dump(
        mode='json',
        exclude={'organization'},
    )

    set_stmt = set_clause('ld', props)
    update_query = (
        f'MATCH (ld:LinkDefinition {{{{slug: {{slug}}}}}})'
        f' -[:BELONGS_TO]->(o:Organization'
        f' {{{{slug: {{org_slug}}}}}})'
        f' {set_stmt}'
        f' WITH ld, o'
        f' OPTIONAL MATCH (p:Project)-[:OWNED_BY]->(:Team)'
        f' -[:BELONGS_TO]->(o)'
        f' WHERE p.links CONTAINS'
        f" ('\"' + ld.slug + '\":')"
        f' WITH ld, o, count(DISTINCT p) AS project_count'
        f' RETURN ld, o, project_count'
    )
    params = {**props, 'slug': original_slug, 'org_slug': org_slug}
    with conflict_on_unique_violation(
        f'Link definition with slug'
        f' {payload.get("slug", original_slug)!r}'
        f' already exists',
    ):
        updated = await db.execute(
            update_query,
            params,
            columns=['ld', 'o', 'project_count'],
        )

    if not updated:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(f'Link definition with slug {original_slug!r} not found'),
        )

    result: dict[str, typing.Any] = graph.parse_agtype(updated[0]['ld'])
    org = graph.parse_agtype(updated[0]['o'])
    result['organization'] = org
    _default_url_rules(result)
    pc = graph.parse_agtype(updated[0]['project_count'])
    result['relationships'] = _projects_relationship(pc or 0)
    return result


async def _migrate_project_links(
    db: graph.Pool,
    org_slug: str,
    slug: str,
    policy: link_policy.LinkPolicy,
) -> int:
    """Rewrite the organization's stored links to satisfy ``policy``.

    Runs when a link definition edit tightens a rule, so the stored
    links follow the rule from then on. The rewrite cannot be undone:
    loosening the rule again does not restore what was removed.

    Best-effort: the definition is already saved, so a failure is logged
    rather than failing the request, and one project's failure does not
    stop the others. Each project is written on its own, with no
    transaction spanning them; the Project Doctor link rule check finds
    the links left behind and offers to fix them.
    Returns the number of links rewritten.
    """
    query: typing.LiteralString = """
    MATCH (p:Project)-[:OWNED_BY]->(:Team)
          -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
    WHERE p.links CONTAINS {needle}
    RETURN p.id AS id, p.links AS links
    """
    try:
        records = await db.execute(
            query,
            {'org_slug': org_slug, 'needle': f'{json.dumps(slug)}:'},
            ['id', 'links'],
        )
    except Exception:
        LOGGER.exception(
            'Could not find the %s links in %s to migrate to the link '
            'definition rules; the Project Doctor reports them',
            slug,
            org_slug,
        )
        return 0
    migrated = failed = 0
    for record in records:
        project_id = record.get('id')
        try:
            project_id = str(graph.parse_agtype(record['id']))
            raw = graph.parse_agtype(record['links'])
            links = json.loads(raw) if isinstance(raw, str) else raw
            if not isinstance(links, dict):
                continue
            url = typing.cast('dict[str, typing.Any]', links).get(slug)
            if not isinstance(url, str) or not url:
                continue
            new_url = link_policy.normalize(url, policy)
            if new_url == url:
                continue
            if await update_project_link(
                db, project_id, slug, new_url, expected=url
            ):
                migrated += 1
        except Exception:
            failed += 1
            LOGGER.exception(
                'Could not migrate the %s link of project %s',
                slug,
                project_id,
            )
    if migrated:
        LOGGER.info(
            'Migrated %d %s link(s) in %s to the link definition rules',
            migrated,
            slug,
            org_slug,
        )
    if failed:
        LOGGER.warning(
            'Could not migrate %d %s link(s) in %s; the Project Doctor '
            'reports them',
            failed,
            slug,
            org_slug,
        )
    return migrated


@link_definitions_router.patch('/{slug}')
async def patch_link_definition(
    org_slug: str,
    slug: str,
    operations: list[json_patch.PatchOperation],
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission(
                'link_definition:write',
            ),
        ),
    ],
) -> dict[str, typing.Any]:
    """Partially update a link definition using JSON Patch (RFC 6902).

    Parameters:
        org_slug: Organization slug from URL path.
        slug: Link definition slug from URL.
        operations: JSON Patch operations.

    Returns:
        The updated link definition.

    Raises:
        400: Invalid patch, read-only path, or validation error.
        404: Link definition not found.
        409: Slug conflict.
        422: Patch test operation failed.

    """
    dynamic_model = await blueprints.get_model(
        db,
        models.LinkDefinition,
    )

    fetch_query = """
    MATCH (ld:LinkDefinition {{slug: {slug}}})
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    RETURN ld, o
    """
    records = await db.execute(
        fetch_query,
        {'slug': slug, 'org_slug': org_slug},
        columns=['ld', 'o'],
    )
    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(f'Link definition with slug {slug!r} not found'),
        )
    existing = graph.parse_agtype(records[0]['ld'])
    existing_org = graph.parse_agtype(records[0]['o'])

    current = dict(existing)
    current.pop('created_at', None)
    current.pop('updated_at', None)
    current.pop('organization', None)
    # A definition stored before the URL rules lacks them; fill them in
    # as the responses do, so a ``replace`` of a rule finds its key.
    _default_url_rules(current)

    patched = json_patch.apply_patch(current, operations)
    patched.pop('organization_slug', None)
    patched.pop('organization', None)
    if 'slug' not in patched:
        patched['slug'] = slug

    result = await _persist_link_definition(
        slug,
        org_slug,
        dynamic_model,
        existing_org,
        patched,
        existing.get('created_at'),
        db,
    )
    policy = link_policy.LinkPolicy.from_node(result)
    if policy.tightens(link_policy.LinkPolicy.from_node(existing)):
        # Project links are keyed by the definition's current slug.
        await _migrate_project_links(db, org_slug, result['slug'], policy)
    return result


@link_definitions_router.delete('/{slug}', status_code=204)
async def delete_link_definition(
    org_slug: str,
    slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission(
                'link_definition:delete',
            ),
        ),
    ],
) -> None:
    """Delete a link definition.

    Parameters:
        org_slug: Organization slug from URL path.
        slug: Link definition slug to delete.

    Raises:
        404: Link definition not found

    """
    query = """
    MATCH (ld:LinkDefinition {{slug: {slug}}})
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    DETACH DELETE ld
    RETURN ld
    """
    records = await db.execute(
        query,
        {'slug': slug, 'org_slug': org_slug},
    )

    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(f'Link definition with slug {slug!r} not found'),
        )
