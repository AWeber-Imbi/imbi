"""OpenAPI schema customization with blueprint-enhanced models.

This module generates OpenAPI documentation with separate request
and response schemas:

- **Request schemas**: Write model + blueprints (writable fields
  only — no timestamps, relationships, or expanded sub-objects)
- **Response schemas**: Write model + blueprints + relationships
  + timestamps

Usage:
    # In app.py lifespan:
    await openapi.refresh_blueprint_models(db)

    # In create_app():
    app.openapi = openapi.create_custom_openapi(app)
"""

import collections.abc
import json
import logging
import re
import threading
import typing

import fastapi.openapi.utils
import pydantic
import starlette.responses

import imbi.common.blueprints
from imbi.api import models as imbi_models
from imbi.common import graph

LOGGER = logging.getLogger(__name__)

# Constant for where to fetch the UI script from
_STOPLIGHT_ELEMENTS_URL = 'https://unpkg.com/@stoplight/elements'

# Cache for blueprint-enhanced write models
_blueprint_models: dict[str, type[pydantic.BaseModel]] = {}

# Cache for blueprint-enhanced response models
_response_models: dict[str, type[pydantic.BaseModel]] = {}

# Cache for relationship edge models (keyed by "Source_Target_EDGE")
_edge_models: dict[str, type[pydantic.BaseModel]] = {}

# Cache for the generated OpenAPI schema
_schema_cache: dict[str, typing.Any] | None = None

# Lock serializing schema regeneration. ``custom_openapi`` is sync and
# called from FastAPI's openapi route handler; within a single worker
# the event loop already serializes sync code, but FastAPI also
# exposes ``app.openapi`` to tooling that may call it from a thread
# pool (Stoplight rendering, schema export scripts, custom routes).
# The lock keeps the build path single-threaded so two cold callers
# don't both pay the full regeneration cost — and protects against
# half-built schemas being observed mid-population.
_schema_cache_lock = threading.Lock()

# OpenAPI operation tags whose endpoints must not be exposed as AI
# tools by downstream consumers (imbi-mcp, imbi-assistant). Operations
# carrying any of these tags are stamped with ``x-imbi-ai-tool: false``
# in the generated schema; the AI services read that extension to drop
# the endpoint from the toolset they build off ``/openapi.json``. Add a
# tag here to hide every operation that carries it from AI tooling.
AI_TOOL_EXCLUDED_TAGS: frozenset[str] = frozenset({'Project: Configuration'})

# Mapping of API paths to their model types
PATH_MODEL_MAPPING: dict[str, str] = {
    '/organizations/{org_slug}/teams/': 'Team',
    '/organizations/{org_slug}/teams/{slug}': 'Team',
    '/organizations/{org_slug}/environments/': 'Environment',
    '/organizations/{org_slug}/environments/{slug}': 'Environment',
    '/organizations/{org_slug}/project-types/': 'ProjectType',
    '/organizations/{org_slug}/project-types/{slug}': 'ProjectType',
    '/organizations/{org_slug}/projects/': 'Project',
    '/organizations/{org_slug}/projects/{project_type_slug}': 'Project',
    '/organizations/{org_slug}/projects/{project_type_slug}/{slug}': 'Project',
}


def blueprint_schema_name(model_name: str, kind: str) -> str:
    """Component-schema name for a blueprint-composed model.

    Deliberately *not* ``f'{model_name}{kind}'``. Blueprint models are
    named after their graph node, and several nodes share a name with a
    distinct endpoint response model -- ``Integration``, ``Project``,
    ``MCPServer``, ``Tag``, ``DocumentTemplate``, ``LinkDefinition``. The
    unnamespaced form collided with the schema FastAPI had already
    derived from the endpoint's own annotations, and because the write
    below is a plain assignment the node shape silently replaced it.
    ``IntegrationResponse`` and ``ProjectResponse`` were both published
    describing something no endpoint returns.

    Args:
        model_name: Graph-node name the blueprint model was built from.
        kind: ``'Request'`` or ``'Response'``.

    """
    return f'{model_name}Blueprint{kind}'


def _claim_schema_name(
    schemas: dict[str, typing.Any],
    name: str,
    model_name: str,
) -> bool:
    """Log and refuse when a blueprint schema would replace another.

    Nothing should reach a name already in ``schemas``: FastAPI writes
    endpoint-derived schemas first, and :func:`blueprint_schema_name`
    keeps blueprint output in its own namespace. A hit means the two
    namespaces have converged again, which is worth an error rather
    than a silently wrong document.

    Returns ``True`` when the caller may write ``name``.

    """
    if name in schemas:
        LOGGER.error(
            'refusing to overwrite component schema %r with the blueprint '
            'model for %r; the endpoint-derived schema is kept',
            name,
            model_name,
        )
        return False
    return True


async def generate_blueprint_models(
    db: graph.Graph,
) -> tuple[
    dict[str, type[pydantic.BaseModel]],
    dict[str, type[pydantic.BaseModel]],
    dict[str, type[pydantic.BaseModel]],
]:
    """Generate write, response, and edge models.

    Returns:
        Tuple of (write_models, response_models, edge_models).

    """
    write_models: dict[str, type[pydantic.BaseModel]] = {}
    response_models: dict[str, type[pydantic.BaseModel]] = {}

    for model_name, model_class in imbi_models.MODEL_TYPES.items():
        try:
            write_model = await imbi.common.blueprints.get_model(
                db, model_class
            )
            write_models[model_name] = write_model
            response_models[model_name] = (
                imbi.common.blueprints.make_response_model(write_model)
            )
            LOGGER.debug(
                'Generated blueprint models for %s',
                model_name,
            )
        except Exception:
            LOGGER.exception(
                'Failed to generate blueprint model for %s',
                model_name,
            )
            write_models[model_name] = model_class
            response_models[model_name] = (
                imbi.common.blueprints.make_response_model(model_class)
            )

    edge_models = await _generate_edge_models(db)
    return write_models, response_models, edge_models


async def _generate_edge_models(
    db: graph.Graph,
) -> dict[str, type[pydantic.BaseModel]]:
    """Generate edge property models from relationship blueprints.

    Queries all enabled relationship blueprints, groups them by
    (source, target, edge), and builds a dynamic Pydantic model
    for each combination.

    """
    from imbi.common import models as common_models

    all_rel_bps = await db.match(
        common_models.Blueprint,
        {'kind': 'relationship', 'enabled': True},
        order_by='priority',
    )

    groups: dict[
        tuple[str, str, str],
        list[common_models.Blueprint],
    ] = {}
    for bp in all_rel_bps:
        key = (bp.source or '', bp.target or '', bp.edge or '')
        groups.setdefault(key, []).append(bp)

    edge_models: dict[str, type[pydantic.BaseModel]] = {}
    for (source, target, edge), bps in groups.items():
        name = f'{source}_{target}_{edge}'
        try:
            edge_base: type[common_models.RelationshipEdge] = type(
                f'{source}{edge.title().replace("_", "")}{target}Edge',
                (common_models.RelationshipEdge,),
                {},
            )
            model = imbi.common.blueprints.apply_blueprints(edge_base, bps)
            edge_models[name] = model
            LOGGER.debug(
                'Generated edge model %s (%d blueprints)',
                name,
                len(bps),
            )
        except Exception:
            LOGGER.exception(
                'Failed to generate edge model for %s',
                name,
            )
    return edge_models


async def refresh_blueprint_models(
    db: graph.Graph,
) -> dict[str, type[pydantic.BaseModel]]:
    """Refresh the cached blueprint models.

    Call this at startup and when blueprints change.

    Returns:
        The updated dictionary of blueprint-enhanced write
        models.

    """
    global _blueprint_models, _response_models
    global _edge_models, _schema_cache

    LOGGER.info('Refreshing blueprint models for OpenAPI schema')
    (
        _blueprint_models,
        _response_models,
        _edge_models,
    ) = await generate_blueprint_models(db)

    _schema_cache = None

    LOGGER.info(
        'Refreshed %d blueprint models, %d edge models',
        len(_blueprint_models),
        len(_edge_models),
    )
    return _blueprint_models


def get_blueprint_models() -> dict[str, type[pydantic.BaseModel]]:
    """Get the currently cached write models."""
    return _blueprint_models


def create_custom_openapi(
    app: fastapi.FastAPI,
) -> typing.Callable[[], dict[str, typing.Any]]:
    """Create a custom OpenAPI generator with separate schemas.

    Generates OpenAPI schema with:
    1. Write schemas for request bodies (no read-only fields)
    2. Response schemas with relationships and timestamps

    """

    def custom_openapi() -> dict[str, typing.Any]:
        global _schema_cache

        if _schema_cache is not None:
            return _schema_cache

        with _schema_cache_lock:
            # Double-check under the lock: a concurrent caller may have
            # populated the cache while we were waiting.
            if _schema_cache is not None:
                return _schema_cache
            schema, had_failure = _build_schema(app)
            # L14: pin the result only when every per-model schema
            # generated cleanly. A partial result is returned to the
            # caller so ``/openapi.json`` doesn't fail outright, but the
            # next request retries from scratch instead of seeing a
            # broken schema for the lifetime of the worker.
            if not had_failure:
                _schema_cache = schema
            else:
                LOGGER.warning(
                    'OpenAPI schema generated with partial failures; '
                    'refusing to cache so the next request can retry'
                )
            return schema

    return custom_openapi


def _build_schema(
    app: fastapi.FastAPI,
) -> tuple[dict[str, typing.Any], bool]:
    """Generate the OpenAPI schema with blueprint-enhanced models.

    Pulled out of ``custom_openapi`` so the locked build path is a
    single straight-line function — easier to reason about than a
    nested closure straddling the lock.

    Returns ``(schema, had_failure)``. The flag is ``True`` when any
    per-model ``model_json_schema`` call raised, or when a blueprint
    schema name was already taken; the caller uses it to decide whether
    the result is safe to cache.
    """
    openapi_schema = fastapi.openapi.utils.get_openapi(
        title=app.title,
        version=app.version,
        openapi_version=app.openapi_version,
        summary=app.summary,
        description=app.description,
        routes=app.routes,
        tags=app.openapi_tags,
        servers=app.servers,
        terms_of_service=app.terms_of_service,
        contact=app.contact,
        license_info=app.license_info,
    )

    if 'components' not in openapi_schema:
        openapi_schema['components'] = {}
    if 'schemas' not in openapi_schema['components']:
        openapi_schema['components']['schemas'] = {}

    schemas = typing.cast(
        dict[str, typing.Any],
        openapi_schema['components']['schemas'],
    )
    _drop_unreferenced_schemas(openapi_schema['paths'], schemas)

    had_failure = False
    # Names a blueprint model wanted but did not get. An operation must
    # not be pointed at one of these: the component still holds the
    # endpoint-derived shape, so the $ref would resolve to something
    # unrelated.
    unwritten: set[str] = set()

    if _blueprint_models:
        for model_name in _blueprint_models:
            write_model = _blueprint_models[model_name]
            resp_model = _response_models[model_name]

            # Write schema (for request bodies)
            write_name = blueprint_schema_name(model_name, 'Request')
            if _claim_schema_name(schemas, write_name, model_name):
                try:
                    schemas[write_name] = write_model.model_json_schema(
                        ref_template=('#/components/schemas/{model}')
                    )
                except Exception:
                    LOGGER.exception(
                        'Failed to generate write schema for %s',
                        model_name,
                    )
                    had_failure = True
                    unwritten.add(write_name)
            else:
                had_failure = True
                unwritten.add(write_name)

            # Response schema (with relationships)
            resp_name = blueprint_schema_name(model_name, 'Response')
            if _claim_schema_name(schemas, resp_name, model_name):
                try:
                    schemas[resp_name] = resp_model.model_json_schema(
                        ref_template=('#/components/schemas/{model}')
                    )
                except Exception:
                    LOGGER.exception(
                        'Failed to generate response schema for %s',
                        model_name,
                    )
                    had_failure = True
                    unwritten.add(resp_name)
            else:
                had_failure = True
                unwritten.add(resp_name)

        _hoist_defs_to_components(schemas)
        _rewrite_path_schemas(openapi_schema, unwritten)

    for edge_name, edge_model in _edge_models.items():
        schema_name = f'{edge_name}EdgeProperties'
        try:
            schemas[schema_name] = edge_model.model_json_schema(
                ref_template=('#/components/schemas/{model}')
            )
        except Exception:
            LOGGER.exception(
                'Failed to generate edge schema for %s',
                edge_name,
            )
            had_failure = True

    if _edge_models:
        _hoist_defs_to_components(schemas)

    _document_string_detail_422(openapi_schema, schemas)
    _mark_ai_excluded_operations(openapi_schema)
    _mark_required_permissions(openapi_schema, app.routes)

    return openapi_schema, had_failure


def _route_permissions(route: typing.Any) -> list[str]:
    """Collect permissions enforced by a route's dependency tree.

    ``require_permission`` returns a closure, so the permission string
    it enforces is not introspectable from the signature; the factory
    tags the closure with ``imbi_permission`` for this purpose. The
    dependency tree is walked because permission dependencies may be
    nested (declared on a router rather than the operation).
    """
    dependant = getattr(route, 'dependant', None)
    if dependant is None:
        return []
    found: list[str] = []

    def walk(dependency: typing.Any) -> None:
        permission = getattr(dependency.call, 'imbi_permission', None)
        if isinstance(permission, str) and permission not in found:
            found.append(permission)
        for sub_dependency in dependency.dependencies:
            walk(sub_dependency)

    walk(dependant)
    return found


def _mark_required_permissions(
    openapi_schema: dict[str, typing.Any],
    routes: collections.abc.Iterable[typing.Any],
) -> None:
    """Stamp ``x-imbi-permission`` with each operation's permissions.

    Permission checks are FastAPI dependencies and so are absent from
    the generated schema. AI consumers (imbi-mcp, imbi-assistant) read
    this extension to filter a caller's toolset down to what that
    caller can actually invoke, rather than surfacing tools that can
    only ever return 403. The value is a list because an operation may
    enforce more than one permission; ``admin`` means admin-only.

    Advisory only -- the API remains the sole enforcement point.
    """
    paths: dict[str, typing.Any] = openapi_schema.get('paths', {})
    for route in routes:
        # ``path_format`` is what FastAPI keys ``paths`` by: it strips
        # converter syntax, so ``/refs/{ref:path}`` is published as
        # ``/refs/{ref}``. Matching on ``path`` would silently skip
        # every converter-typed route, leaving it unstamped and so
        # indistinguishable from an unguarded operation.
        path = getattr(route, 'path_format', None) or getattr(
            route, 'path', None
        )
        methods = getattr(route, 'methods', None)
        # Routes hidden from the schema (``/docs``, ``/redoc``) have no
        # entry in ``paths``.
        if not methods or path not in paths:
            continue
        permissions = _route_permissions(route)
        if not permissions:
            continue
        ops = typing.cast(dict[str, typing.Any], paths[path])
        for method in methods:
            operation = ops.get(method.lower())
            if operation is not None:
                op = typing.cast(dict[str, typing.Any], operation)
                op['x-imbi-permission'] = permissions


def _document_string_detail_422(
    openapi_schema: dict[str, typing.Any],
    schemas: dict[str, typing.Any],
) -> None:
    """Document the string-detail 422 next to the validation error.

    FastAPI documents every 422 as ``HTTPValidationError`` (a list of
    field errors), but many routes also raise
    ``HTTPException(422, detail=str)``. This adds ``HTTPError``
    (``{detail: string}``) as the other body a 422 can have.
    """
    validation = {'$ref': '#/components/schemas/HTTPValidationError'}
    string_detail = {'$ref': '#/components/schemas/HTTPError'}
    for path_ops in openapi_schema.get('paths', {}).values():
        for operation in path_ops.values():
            media = (
                operation.get('responses', {})
                .get('422', {})
                .get('content', {})
                .get('application/json')
            )
            if media and media.get('schema') == validation:
                media['schema'] = {'anyOf': [validation, string_detail]}
                schemas.setdefault(
                    'HTTPError',
                    {
                        'title': 'HTTPError',
                        'type': 'object',
                        'properties': {
                            'detail': {'title': 'Detail', 'type': 'string'}
                        },
                        'required': ['detail'],
                    },
                )


def _mark_ai_excluded_operations(
    openapi_schema: dict[str, typing.Any],
) -> None:
    """Flag operations that must not be built into AI tools.

    Stamps ``x-imbi-ai-tool: false`` on every operation whose tags
    intersect :data:`AI_TOOL_EXCLUDED_TAGS`. Downstream consumers
    (imbi-mcp, imbi-assistant) read this extension to exclude the
    endpoint from the toolset they build from ``/openapi.json``.
    """
    paths: dict[str, typing.Any] = openapi_schema.get('paths', {})
    for path_ops in paths.values():
        if not isinstance(path_ops, dict):
            continue
        ops = typing.cast(dict[str, typing.Any], path_ops)
        for operation in ops.values():
            if not isinstance(operation, dict):
                continue
            op = typing.cast(dict[str, typing.Any], operation)
            if AI_TOOL_EXCLUDED_TAGS.intersection(op.get('tags', ())):
                op['x-imbi-ai-tool'] = False


_COMPONENT_REF = re.compile(r'"#/components/schemas/([^"]+)"')


def _drop_unreferenced_schemas(
    paths: dict[str, typing.Any],
    schemas: dict[str, typing.Any],
) -> None:
    """Remove the component schemas that no operation reaches.

    FastAPI adds a component for each model that a field annotation
    names, also when a validator gives the field a different schema
    (``Blueprint.json_schema``). fastmcp parses each component, and
    the ``Schema`` AST has fields named ``anyOf`` and ``$ref`` that it
    reads as schema keywords (IMBI-2C).

    """
    pending = set(_COMPONENT_REF.findall(json.dumps(paths)))
    reached: set[str] = set()
    while pending:
        name = pending.pop()
        if name in reached or name not in schemas:
            continue
        reached.add(name)
        pending |= set(_COMPONENT_REF.findall(json.dumps(schemas[name])))
    for name in set(schemas) - reached:
        del schemas[name]


def _hoist_defs_to_components(
    schemas: dict[str, typing.Any],
) -> None:
    """Move embedded ``$defs`` to top-level component schemas.

    ``model_json_schema(ref_template='#/components/schemas/{model}')``
    generates ``$ref`` values pointing to ``#/components/schemas/X``
    but embeds the actual definitions in a local ``$defs`` block.
    This hoists those definitions so the references resolve
    correctly when consumers (e.g. fastmcp) extract individual
    schemas.

    """
    for schema in list(schemas.values()):
        defs = schema.pop('$defs', None)
        if not defs:
            continue
        for def_name, def_schema in defs.items():
            if def_name not in schemas:
                schemas[def_name] = def_schema


def _rewrite_path_schemas(
    openapi_schema: dict[str, typing.Any],
    unwritten: set[str] | None = None,
) -> None:
    """Rewrite path schemas for request and response.

    Request bodies use write schemas (writable fields only).
    Response bodies use response schemas (with relationships).

    Args:
        openapi_schema: Document to rewrite in place.
        unwritten: Blueprint schema names that were not written to
            ``components.schemas``. Operations needing one are left as
            FastAPI produced them; a ``$ref`` to a name the blueprint
            pass did not write would resolve to an unrelated schema.

    """
    absent = unwritten or set()
    paths: dict[str, typing.Any] = openapi_schema.get(
        'paths',
        {},
    )

    for path, model_type in PATH_MODEL_MAPPING.items():
        if path not in paths:
            continue

        request_name = blueprint_schema_name(model_type, 'Request')
        response_name = blueprint_schema_name(model_type, 'Response')
        request_ref = {'$ref': f'#/components/schemas/{request_name}'}
        response_ref = {'$ref': f'#/components/schemas/{response_name}'}
        array_ref: dict[str, typing.Any] = {
            'type': 'array',
            'items': response_ref,
        }

        path_ops: dict[str, typing.Any] = paths[path]
        for method, operation in path_ops.items():
            if not isinstance(operation, dict):
                continue

            op = typing.cast(dict[str, typing.Any], operation)

            if method in ('post', 'put', 'patch'):
                if request_name not in absent:
                    _rewrite_request_body(op, request_ref)

            if response_name not in absent:
                _rewrite_response_schemas(
                    op,
                    path,
                    method,
                    response_ref,
                    array_ref,
                )


def _rewrite_request_body(
    operation: dict[str, typing.Any],
    schema_ref: dict[str, str],
) -> None:
    """Rewrite request body schema."""
    request_body = operation.get('requestBody')
    if not isinstance(request_body, dict):
        return
    rb = typing.cast(dict[str, typing.Any], request_body)

    content = rb.get('content')
    if not isinstance(content, dict):
        return
    ct = typing.cast(dict[str, typing.Any], content)

    json_content = ct.get('application/json')
    if isinstance(json_content, dict):
        json_content['schema'] = schema_ref


def _rewrite_response_schemas(
    operation: dict[str, typing.Any],
    path: str,
    method: str,
    single_ref: dict[str, str],
    array_ref: dict[str, typing.Any],
) -> None:
    """Rewrite response schemas to reference response models."""
    responses = operation.get('responses')
    if not isinstance(responses, dict):
        return
    resp_map = typing.cast(dict[str, typing.Any], responses)

    for status in ('200', '201'):
        response = resp_map.get(status)
        if not isinstance(response, dict):
            continue
        resp = typing.cast(dict[str, typing.Any], response)

        content = resp.get('content')
        if not isinstance(content, dict):
            continue
        ct = typing.cast(dict[str, typing.Any], content)

        json_content = ct.get('application/json')
        if not isinstance(json_content, dict):
            continue

        if path.endswith('/') and method == 'get':
            json_content['schema'] = array_ref
        else:
            json_content['schema'] = single_ref


def clear_schema_cache() -> None:
    """Clear the cached OpenAPI schema.

    Acquires ``_schema_cache_lock`` so a concurrent in-flight build
    cannot win the race and re-populate the cache after we clear it.
    """
    global _schema_cache
    with _schema_cache_lock:
        _schema_cache = None
    LOGGER.debug('Cleared OpenAPI schema cache')


async def stoplights_html(
    req: fastapi.Request,
) -> starlette.responses.HTMLResponse:
    """Expose the API using Stoplight Elements.

    https://docs.stoplight.io/docs/elements/a71d7fcfefcd6-elements-in-html
    """
    app = typing.cast(fastapi.FastAPI, req.app)
    openapi_url = req.scope.get('root_path', '').removesuffix('/')
    openapi_url += app.openapi_url
    elements_url = _STOPLIGHT_ELEMENTS_URL.removesuffix('/')
    return starlette.responses.HTMLResponse(
        '<!DOCTYPE html><html><head>'
        f'<title>{app.title}</title>'
        f'<script src="{elements_url}/web-components.min.js"></script>'
        f'<link rel="stylesheet" href="{elements_url}/styles.min.css">'
        '</head><body>'
        '<noscript>Stoplights documentation requires JavaScript</noscript>'
        f'<elements-api apiDescriptionUrl="{openapi_url}" router="hash">'
        '</elements-api>'
        '</body></html>'
    )
