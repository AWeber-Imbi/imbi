"""Blueprint CRUD endpoints"""

import asyncio
import json
import logging
import typing

import fastapi
import pydantic

from imbi.api import openapi
from imbi.api.auth import permissions
from imbi.api.endpoints._helpers import conflict_on_unique_violation
from imbi.api.scoring import OptionalValkeyClient
from imbi.api.scoring import queue as score_queue
from imbi.common import graph, models
from imbi.common import patch as json_patch

LOGGER = logging.getLogger(__name__)

blueprint_router = fastapi.APIRouter(prefix='/blueprints', tags=['Blueprints'])

# The virtual type used in URL paths for relationship blueprints.
_RELATIONSHIP = 'relationship'

BlueprintType = typing.Literal[
    'Team',
    'Environment',
    'ProjectType',
    'Project',
    'Organization',
    'Integration',
    'Ticket',
    'Deployment',
    'relationship',
]


async def _enqueue_for_blueprint(
    db: graph.Graph,
    client: OptionalValkeyClient,
    blueprint: models.Blueprint,
) -> None:
    try:
        if blueprint.type != 'Project':
            return
        type_slugs: list[str] = []
        if blueprint.filter and blueprint.filter.project_type:
            type_slugs = list(blueprint.filter.project_type)
        if type_slugs:
            id_lists = await asyncio.gather(
                *[score_queue.all_project_ids(db, ts) for ts in type_slugs]
            )
            ids = [pid for sublist in id_lists for pid in sublist]
        else:
            ids = await score_queue.all_project_ids(db)
        await asyncio.gather(
            *[
                score_queue.enqueue_recompute(client, pid, 'blueprint_change')
                for pid in ids
            ]
        )
    except Exception:
        LOGGER.exception(
            'Failed to enqueue blueprint recomputes for %s',
            blueprint.slug,
        )


def _check_patterns(blueprint: models.Blueprint) -> None:
    """Refuse a new or changed schema with a pattern that the regex
    engine cannot use. The model checks only a schema sent as an
    object, as a stored schema is a JSON string."""
    try:
        models.check_patterns(blueprint.json_schema)
    except ValueError as err:
        raise fastapi.HTTPException(status_code=400, detail=str(err)) from err


def _decode_schema_value(
    op: json_patch.PatchOperation,
) -> json_patch.PatchOperation:
    """Decode a JSON string value aimed at ``/json_schema`` itself.

    The PATCH endpoint patches json_schema as an object, but the API
    returns it as a string, so a client may send that string back in a
    ``test`` (or ``add``/``replace``). Decode it to match the target.
    """
    if op.path != '/json_schema' or not isinstance(op.value, str):
        return op
    try:
        value = json.loads(op.value)
    except ValueError:
        return op
    return op.model_copy(update={'value': value})


def _canonical(value: typing.Any) -> str:
    """Serialize ``value`` in a form that tells 1 and true apart."""
    return json.dumps(value, sort_keys=True)


def _match_params(
    path_type: str,
    slug: str,
) -> dict[str, typing.Any]:
    """Build graph match parameters from a URL path type + slug.

    Node blueprints use ``type`` + ``slug``; relationship
    blueprints use ``kind='relationship'`` + ``slug``.
    """
    if path_type == _RELATIONSHIP:
        return {'kind': _RELATIONSHIP, 'slug': slug}
    return {'type': path_type, 'slug': slug}


@blueprint_router.post(
    '/',
    response_model=models.Blueprint,
    status_code=201,
)
async def create_blueprint(
    blueprint: models.Blueprint,
    db: graph.Pool,
    valkey_client: OptionalValkeyClient,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('blueprint:write'),
        ),
    ],
) -> models.Blueprint:
    """Create a new blueprint node in the graph database."""
    _check_patterns(blueprint)
    if blueprint.kind == _RELATIONSHIP:
        match_on = ['slug', 'kind']
    else:
        match_on = ['slug', 'type']
    with conflict_on_unique_violation(
        f'Blueprint with name {blueprint.name!r} already exists',
    ):
        await db.merge(blueprint, match_on=match_on)
    try:
        await openapi.refresh_blueprint_models(db)
    except Exception:
        LOGGER.exception('Failed to refresh blueprint models')
    await _enqueue_for_blueprint(db, valkey_client, blueprint)
    return blueprint


@blueprint_router.get(
    '/',
    response_model=list[models.Blueprint],
)
async def list_blueprints(
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('blueprint:read'),
        ),
    ],
    enabled: bool | None = None,
) -> list[models.Blueprint]:
    """Retrieve all blueprints, optionally filtered."""
    parameters: dict[str, typing.Any] = {}
    if enabled is not None:
        parameters['enabled'] = enabled

    return await db.match(
        models.Blueprint,
        parameters if parameters else None,
        order_by='name',
    )


@blueprint_router.get(
    '/{type}',
    response_model=list[models.Blueprint],
)
async def list_blueprints_by_type(
    blueprint_type: typing.Annotated[
        BlueprintType,
        fastapi.Path(alias='type'),
    ],
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('blueprint:read'),
        ),
    ],
    enabled: bool | None = None,
) -> list[models.Blueprint]:
    """Retrieve blueprints filtered by node type or relationship."""
    parameters: dict[str, typing.Any] = {}
    if blueprint_type == _RELATIONSHIP:
        parameters['kind'] = _RELATIONSHIP
    else:
        parameters['type'] = blueprint_type
    if enabled is not None:
        parameters['enabled'] = enabled

    return await db.match(models.Blueprint, parameters, order_by='name')


@blueprint_router.get(
    '/{type}/{slug}',
    response_model=models.Blueprint,
)
async def get_blueprint(
    blueprint_type: typing.Annotated[
        BlueprintType,
        fastapi.Path(alias='type'),
    ],
    slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('blueprint:read'),
        ),
    ],
) -> models.Blueprint:
    """Retrieve a blueprint by type (or 'relationship') and slug."""
    results = await db.match(
        models.Blueprint,
        _match_params(blueprint_type, slug),
    )
    blueprint = results[0] if results else None
    if blueprint is None:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(
                f'Blueprint with slug {slug!r} and '
                f'type {blueprint_type!r} not found'
            ),
        )
    return blueprint


@blueprint_router.patch(
    '/{type}/{slug}',
    response_model=models.Blueprint,
)
async def patch_blueprint(
    blueprint_type: typing.Annotated[
        BlueprintType,
        fastapi.Path(alias='type'),
    ],
    slug: str,
    operations: list[json_patch.PatchOperation],
    db: graph.Pool,
    valkey_client: OptionalValkeyClient,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('blueprint:write'),
        ),
    ],
) -> models.Blueprint:
    """Partially update a blueprint using JSON Patch (RFC 6902).

    Parameters:
        blueprint_type: Blueprint type from URL (or 'relationship').
        slug: Blueprint slug from URL.
        operations: JSON Patch operations.

    Returns:
        The updated blueprint.

    Raises:
        400: Invalid patch, read-only path, or slug/type mismatch.
        404: Blueprint not found.
        422: Patch test failed or validation error.

    """
    results = await db.match(
        models.Blueprint,
        _match_params(blueprint_type, slug),
    )
    existing = results[0] if results else None
    if existing is None:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(
                f'Blueprint with slug {slug!r} and '
                f'type {blueprint_type!r} not found'
            ),
        )

    current = existing.model_dump(mode='json')
    current.pop('created_at', None)
    current.pop('updated_at', None)
    # The model dumps json_schema as a JSON string. Patch it as an
    # object so a path inside it (/json_schema/properties/...) resolves.
    stored_schema: str = current['json_schema']
    current['json_schema'] = json.loads(stored_schema)

    patched = json_patch.apply_patch(
        current, [_decode_schema_value(op) for op in operations]
    )
    # Compare serialized forms: == treats 1 and true as equal, which
    # would drop an edit that only swaps a number for a boolean.
    schema_changed = _canonical(patched.get('json_schema')) != _canonical(
        current['json_schema']
    )
    if not schema_changed:
        # Unchanged: hand back the stored string, so the model loads it
        # the way it loads any stored schema (no pattern check).
        patched['json_schema'] = stored_schema

    if patched.get('slug') != slug:
        raise fastapi.HTTPException(
            status_code=400,
            detail='Blueprint slug cannot be changed via PATCH',
        )
    if blueprint_type == _RELATIONSHIP:
        if patched.get('kind') != _RELATIONSHIP:
            raise fastapi.HTTPException(
                status_code=400,
                detail='Blueprint kind must remain relationship',
            )
        match_on = ['slug', 'kind']
    else:
        if patched.get('type') != blueprint_type:
            raise fastapi.HTTPException(
                status_code=400,
                detail='Blueprint type cannot be changed via PATCH',
            )
        match_on = ['slug', 'type']

    try:
        blueprint = models.Blueprint(**patched)
    except pydantic.ValidationError as e:
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Validation error: {e.errors()}',
        ) from e
    if schema_changed:
        _check_patterns(blueprint)

    await db.merge(blueprint, match_on=match_on)
    try:
        await openapi.refresh_blueprint_models(db)
    except Exception:
        LOGGER.exception('Failed to refresh blueprint models')
    await _enqueue_for_blueprint(db, valkey_client, blueprint)
    return blueprint


@blueprint_router.delete('/{type}/{slug}', status_code=204)
async def delete_blueprint(
    blueprint_type: typing.Annotated[
        BlueprintType,
        fastapi.Path(alias='type'),
    ],
    slug: str,
    db: graph.Pool,
    valkey_client: OptionalValkeyClient,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('blueprint:delete'),
        ),
    ],
) -> None:
    """Delete a blueprint by type (or 'relationship') and slug."""
    existing = await db.match(
        models.Blueprint,
        _match_params(blueprint_type, slug),
    )
    if blueprint_type == _RELATIONSHIP:
        match_clause = (
            "MATCH (n:Blueprint {{slug: {slug}, kind: 'relationship'}})"
        )
    else:
        match_clause = (
            'MATCH (n:Blueprint {{slug: {slug}, type: {blueprint_type}}})'
        )
    query: typing.LiteralString = match_clause + ' DETACH DELETE n RETURN n'
    records = await db.execute(
        query,
        {
            'slug': slug,
            'blueprint_type': blueprint_type,
        },
    )
    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(
                f'Blueprint with slug {slug!r} and '
                f'type {blueprint_type!r} not found'
            ),
        )
    try:
        await openapi.refresh_blueprint_models(db)
    except Exception:
        LOGGER.exception('Failed to refresh blueprint models')
    if existing:
        await _enqueue_for_blueprint(db, valkey_client, existing[0])
