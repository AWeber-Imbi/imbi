"""Project type management endpoints."""

import datetime
import logging
import typing

import fastapi
import pydantic

from imbi.api import blueprint_attributes
from imbi.api.auth import permissions
from imbi.api.endpoints import documents
from imbi.api.endpoints._helpers import conflict_on_unique_violation
from imbi.api.graph_sql import props_template, set_clause
from imbi.api.relationships import relationship_link
from imbi.common import blueprints, graph, models
from imbi.common import patch as json_patch

LOGGER = logging.getLogger(__name__)

project_types_router = fastapi.APIRouter(tags=['Project Types'])


def _project_type_relationships(
    request: fastapi.Request,
    org_slug: str,
    pt_slug: str,
    project_count: int,
) -> dict[str, models.RelationshipLink]:
    projects_url = request.app.url_path_for('list_projects', org_slug=org_slug)
    return {
        'projects': relationship_link(
            f'{projects_url}?project-type={pt_slug}',
            project_count,
        ),
    }


@project_types_router.post('/', status_code=201)
async def create_project_type(
    org_slug: str,
    data: dict[str, typing.Any],
    request: fastapi.Request,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project_type:create'),
        ),
    ],
) -> dict[str, typing.Any]:
    """Create a new project type linked to an organization.

    Parameters:
        org_slug: Organization slug from URL path.
        data: Project type data including base fields.

    Returns:
        The created project type.

    Raises:
        400: Invalid data
        404: Organization not found
        409: Project type with slug already exists

    """
    payload = dict(data)
    payload.pop('organization_slug', None)
    payload.pop('organization', None)

    dynamic_model = await blueprints.get_model(
        db,
        models.ProjectType,
    )

    try:
        project_type = dynamic_model(
            organization=models.Organization(
                name='',
                slug=org_slug,
            ),
            **payload,
        )
    except pydantic.ValidationError as e:
        LOGGER.warning(
            'Validation error creating project type: %s',
            e,
        )
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Validation error: {e.errors()}',
        ) from e

    now = datetime.datetime.now(datetime.UTC)
    project_type.created_at = now
    project_type.updated_at = now
    props = project_type.model_dump(
        mode='json',
        exclude={'organization'},
    )

    create_tpl = props_template(props)
    query = (
        f'MATCH (o:Organization {{{{slug: {{org_slug}}}}}})'
        f' CREATE (pt:ProjectType {create_tpl})'
        f' CREATE (pt)-[:BELONGS_TO]->(o)'
        f' RETURN pt, o'
    )
    params = {**props, 'org_slug': org_slug}
    with conflict_on_unique_violation(
        f'Project type with slug {props["slug"]!r} already exists',
    ):
        records = await db.execute(
            query,
            params,
            columns=['pt', 'o'],
        )

    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(f'Organization with slug {org_slug!r} not found'),
        )

    pt_props: dict[str, typing.Any] = graph.parse_agtype(records[0]['pt'])
    org_props = graph.parse_agtype(records[0]['o'])
    pt_props['organization'] = org_props
    pt_props['relationships'] = _project_type_relationships(
        request, org_slug, pt_props['slug'], 0
    )
    return pt_props


@project_types_router.get('/')
async def list_project_types(
    org_slug: str,
    request: fastapi.Request,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project_type:read'),
        ),
    ],
    include_schema: bool = False,
) -> list[dict[str, typing.Any]]:
    """List all project types in an organization.

    Parameters:
        org_slug: Organization slug from URL path.
        include_schema: When true, each project type gains a
            ``schema`` key listing the blueprint-defined attributes
            (``field``, ``type``, ``format``, ``enum``) that projects
            of that type can be filtered on via the project listing's
            ``filter`` parameter.

    Returns:
        Project types ordered by name, each including their
        organization and relationships.

    """
    query = """
    MATCH (pt:ProjectType)
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    OPTIONAL MATCH (p:Project)-[:TYPE]->(pt)
    WITH pt, o, count(DISTINCT p) AS project_count
    RETURN pt, o, project_count
    ORDER BY pt.name
    """
    project_types: list[dict[str, typing.Any]] = []
    records = await db.execute(
        query,
        {'org_slug': org_slug},
        columns=['pt', 'o', 'project_count'],
    )
    bps = (
        await blueprint_attributes.project_blueprints(db)
        if include_schema
        else []
    )
    for record in records:
        pt = graph.parse_agtype(record['pt'])
        org = graph.parse_agtype(record['o'])
        pt['organization'] = org
        pc = graph.parse_agtype(record['project_count'])
        pt['relationships'] = _project_type_relationships(
            request, org_slug, pt['slug'], pc or 0
        )
        if include_schema:
            pt['schema'] = [
                attr.model_dump()
                for attr in blueprint_attributes.resolve(
                    bps, pt['slug']
                ).values()
            ]
        project_types.append(pt)
    return project_types


@project_types_router.get('/{slug}')
async def get_project_type(
    org_slug: str,
    slug: str,
    request: fastapi.Request,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project_type:read'),
        ),
    ],
) -> dict[str, typing.Any]:
    """Get a project type by slug.

    Parameters:
        org_slug: Organization slug from URL path.
        slug: Project type slug identifier.

    Returns:
        Project type with organization and relationships.

    Raises:
        404: Project type not found

    """
    query = """
    MATCH (pt:ProjectType {{slug: {slug}}})
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    OPTIONAL MATCH (p:Project)-[:TYPE]->(pt)
    WITH pt, o, count(DISTINCT p) AS project_count
    RETURN pt, o, project_count
    """
    records = await db.execute(
        query,
        {'slug': slug, 'org_slug': org_slug},
        columns=['pt', 'o', 'project_count'],
    )

    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(f'Project type with slug {slug!r} not found'),
        )

    pt: dict[str, typing.Any] = graph.parse_agtype(records[0]['pt'])
    org = graph.parse_agtype(records[0]['o'])
    pt['organization'] = org
    pc = graph.parse_agtype(records[0]['project_count'])
    pt['relationships'] = _project_type_relationships(
        request, org_slug, pt['slug'], pc or 0
    )
    return pt


async def _persist_project_type(
    original_slug: str,
    org_slug: str,
    pt_model: type,
    existing_org: dict[str, typing.Any],
    payload: dict[str, typing.Any],
    existing_created_at: str | None,
    request: fastapi.Request,
    db: graph.Pool,
) -> dict[str, typing.Any]:
    """Validate, stamp timestamps, and persist a project type to the graph.

    Parameters:
        original_slug: Current slug to match on in Cypher.
        org_slug: Organization slug for the BELONGS_TO edge.
        pt_model: Dynamic Pydantic model (from blueprints.get_model).
        existing_org: Parsed org dict from the graph (for organization
            field).
        payload: New field values (slug, name, description, etc.).
        existing_created_at: ISO string from existing node or None.
        db: Graph database connection.

    Returns:
        Updated project type dict with organization and relationships.

    Raises:
        HTTPException 400: Validation error.
        HTTPException 404: Project type not found.
        HTTPException 409: Slug conflict.

    """
    try:
        project_type = pt_model(
            organization=existing_org,
            **payload,
        )
    except pydantic.ValidationError as e:
        LOGGER.warning(
            'Validation error persisting project type: %s',
            e,
        )
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Validation error: {e.errors()}',
        ) from e

    project_type.created_at = (
        datetime.datetime.fromisoformat(existing_created_at)
        if existing_created_at
        else datetime.datetime.now(datetime.UTC)
    )
    project_type.updated_at = datetime.datetime.now(datetime.UTC)
    props = project_type.model_dump(
        mode='json',
        exclude={'organization'},
    )

    set_stmt = set_clause('pt', props)
    update_query = (
        f'MATCH (pt:ProjectType {{{{slug: {{slug}}}}}})'
        f' -[:BELONGS_TO]->(o:Organization'
        f' {{{{slug: {{org_slug}}}}}})'
        f' {set_stmt}'
        f' WITH pt, o'
        f' OPTIONAL MATCH (p:Project)-[:TYPE]->(pt)'
        f' WITH pt, o, count(DISTINCT p) AS project_count'
        f' RETURN pt, o, project_count'
    )
    params = {**props, 'slug': original_slug, 'org_slug': org_slug}
    with conflict_on_unique_violation(
        f'Project type with slug'
        f' {payload.get("slug", original_slug)!r}'
        f' already exists',
    ):
        updated = await db.execute(
            update_query,
            params,
            columns=['pt', 'o', 'project_count'],
        )

    if not updated:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(f'Project type with slug {original_slug!r} not found'),
        )

    pt: dict[str, typing.Any] = graph.parse_agtype(updated[0]['pt'])
    org = graph.parse_agtype(updated[0]['o'])
    pt['organization'] = org
    pc = graph.parse_agtype(updated[0]['project_count'])
    pt['relationships'] = _project_type_relationships(
        request, org_slug, pt['slug'], pc or 0
    )
    return pt


@project_types_router.patch('/{slug}')
async def patch_project_type(
    org_slug: str,
    slug: str,
    operations: list[json_patch.PatchOperation],
    request: fastapi.Request,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project_type:update'),
        ),
    ],
) -> dict[str, typing.Any]:
    """Partially update a project type using JSON Patch (RFC 6902).

    Parameters:
        org_slug: Organization slug from URL path.
        slug: Project type slug from URL.
        operations: JSON Patch operations.

    Returns:
        The updated project type.

    Raises:
        400: Invalid patch, read-only path, or validation error.
        404: Project type not found.
        409: Slug conflict.
        422: Patch test operation failed.

    """
    dynamic_model = await blueprints.get_model(
        db,
        models.ProjectType,
    )

    fetch_query = """
    MATCH (pt:ProjectType {{slug: {slug}}})
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    RETURN pt, o
    """
    records = await db.execute(
        fetch_query,
        {'slug': slug, 'org_slug': org_slug},
        columns=['pt', 'o'],
    )
    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(f'Project type with slug {slug!r} not found'),
        )
    existing = graph.parse_agtype(records[0]['pt'])
    existing_org = graph.parse_agtype(records[0]['o'])

    current = dict(existing)
    current.pop('created_at', None)
    current.pop('updated_at', None)
    current.pop('organization', None)
    current.setdefault('sort_order', 0)

    patched = json_patch.apply_patch(current, operations)
    patched.pop('organization_slug', None)
    patched.pop('organization', None)
    if 'slug' not in patched:
        patched['slug'] = slug

    return await _persist_project_type(
        slug,
        org_slug,
        dynamic_model,
        existing_org,
        patched,
        existing.get('created_at'),
        request,
        db,
    )


@project_types_router.delete('/{slug}', status_code=204)
async def delete_project_type(
    org_slug: str,
    slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission(
                'project_type:delete',
            ),
        ),
    ],
) -> None:
    """Delete a project type.

    Parameters:
        org_slug: Organization slug from URL path.
        slug: Project type slug to delete.

    Raises:
        404: Project type not found

    """
    type_id = await documents.vertex_id(db, 'ProjectType', org_slug, slug)
    records = (
        await documents.delete_attached(
            db,
            """
    MATCH (target:ProjectType {{id: {id}, slug: {slug}}})
          -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
    """,
            {'id': type_id, 'slug': slug, 'org_slug': org_slug},
            """
    MATCH (pt:ProjectType {{id: {id}, slug: {slug}}})
          -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
    DETACH DELETE pt
    RETURN pt
    """,
            ['pt'],
            documents.attachment_lock_key('project_type', type_id),
        )
        if type_id is not None
        else []
    )

    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(f'Project type with slug {slug!r} not found'),
        )
