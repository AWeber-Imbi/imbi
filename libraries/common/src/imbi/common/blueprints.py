import datetime
import ipaddress
import logging
import operator
import types
import typing
import uuid

import pydantic
import pydantic_core

from imbi.common import graph, models

LOGGER = logging.getLogger(__name__)

#: The string formats that :func:`_checks` tests. The pydantic types of
#: :func:`_map_string_type` check ``email``, ``uri``, and the dates.
_FORMATS: dict[str, typing.Callable[[str], object]] = {
    'uuid': uuid.UUID,
    'ipv4': ipaddress.IPv4Address,
    'ipv6': ipaddress.IPv6Address,
}


def _coerce_enum_case(
    enum_values: list[str],
) -> typing.Callable[[typing.Any], typing.Any]:
    """Return a validator that coerces values to match enum case."""
    lookup = {v.casefold(): v for v in enum_values}

    def _coerce(value: typing.Any) -> typing.Any:
        if isinstance(value, str):
            return lookup.get(value.casefold(), value)
        return value

    return _coerce


def _map_string_type(
    prop_schema: typing.Any,
) -> tuple[type[typing.Any], list[str] | None]:
    """Map JSON Schema string format to a Python type.

    Returns a tuple of ``(field_type, enum_values)`` where
    ``enum_values`` is the list of enum strings when the schema
    declares a string enum, and ``None`` otherwise. Callers use
    ``enum_values`` to decide whether to wrap the field in a
    case-coercing validator.
    """
    format_type = getattr(prop_schema, 'format', None)
    if format_type == 'email':
        return pydantic.EmailStr, None
    elif format_type in ('uri', 'url'):
        return pydantic.HttpUrl, None
    elif format_type == 'date-time':
        return datetime.datetime, None
    elif format_type == 'date':
        return datetime.date, None
    elif format_type == 'time':
        return datetime.time, None

    # Check for enum constraint
    enum_values = getattr(prop_schema, 'enum', None)
    if (
        enum_values
        and isinstance(enum_values, list)
        and all(isinstance(v, str) for v in enum_values)
    ):
        # Create Literal type from enum values
        literal_type: typing.Any = operator.getitem(
            typing.Literal, tuple(enum_values)
        )
        return literal_type, list(enum_values)

    return str, None


def _checks(
    prop_schema: typing.Any, field_type: typing.Any
) -> list[typing.Any]:
    """Return the constraints of the JSON Schema keywords that the type
    of a property does not check: ``pattern``, ``minLength``, and
    ``maxLength`` of a string, the formats of :data:`_FORMATS`, and
    ``multipleOf`` of a number.

    A pattern is a search, as in JSON Schema. pydantic checks it with a
    linear-time engine (see :func:`models.pattern_error`).
    """
    checks: list[typing.Any] = []
    # A string enum is a Literal; its checks run after the case
    # coercion of apply_blueprints.
    if field_type is str or typing.get_origin(field_type) is typing.Literal:
        pattern = _pattern(getattr(prop_schema, 'pattern', None))
        min_length = getattr(prop_schema, 'min_length', None)
        max_length = getattr(prop_schema, 'max_length', None)
        if (pattern, min_length, max_length) != (None, None, None):
            checks.append(
                pydantic.StringConstraints(
                    pattern=pattern,
                    min_length=min_length,
                    max_length=max_length,
                )
            )
        fmt = getattr(prop_schema, 'format', None) or ''
        if parse := _FORMATS.get(fmt):
            checks.append(pydantic.AfterValidator(_format_check(fmt, parse)))
    elif field_type in (int, float):
        if multiple_of := getattr(prop_schema, 'multiple_of', None):
            checks.append(pydantic.Field(multiple_of=multiple_of))
    return checks


def _pattern(pattern: str | None) -> str | None:
    """Return ``pattern``; ``None`` for one that the regex engine cannot
    use, which only a blueprint saved before the save check has."""
    if pattern is not None and models.pattern_error(pattern):
        LOGGER.warning('Skipping the unsupported pattern %r', pattern)
        return None
    return pattern


def _format_check(
    fmt: str, parse: typing.Callable[[str], object]
) -> typing.Callable[[str], str]:
    def check(value: str) -> str:
        try:
            parsed = parse(value)
            # uuid.UUID also takes braces, urn:uuid:, and no hyphens.
            if fmt == 'uuid' and str(parsed) != value.lower():
                raise ValueError(value)
        except ValueError:
            raise pydantic_core.PydanticCustomError(
                'string_format',
                'String should be a valid {format}',
                {'format': fmt},
            ) from None
        return value

    return check


def _with_checks(
    field_type: typing.Any, prop_schema: typing.Any
) -> typing.Any:
    """Return ``field_type`` with the constraints of :func:`_checks`."""
    checks = _checks(prop_schema, field_type)
    return typing.Annotated[field_type, *checks] if checks else field_type


def _map_array_type(prop_schema: typing.Any) -> type[typing.Any]:
    """Map JSON Schema array to appropriate list type"""
    items_schema = getattr(prop_schema, 'items', None)
    if not items_schema:
        return list

    item_types: dict[str, type[typing.Any]] = {
        'string': str,
        'integer': int,
        'number': float,
        'boolean': bool,
    }
    item_type = item_types.get(getattr(items_schema, 'type', None) or '')
    if item_type is None:
        return list
    # A GenericAlias, as list[...] cannot take a computed item type.
    return typing.cast(
        'type[typing.Any]',
        types.GenericAlias(list, (_with_checks(item_type, items_schema),)),
    )


def _map_schema_type_to_python(
    prop_schema: typing.Any,
) -> tuple[type[typing.Any], list[str] | None]:
    """Map JSON Schema type to a Python type.

    Returns a tuple of ``(field_type, enum_values)``.
    ``enum_values`` is only populated for string enum schemas;
    it is ``None`` for every other JSON Schema type.
    """
    json_type = getattr(prop_schema, 'type', None)

    if json_type == 'string':
        return _map_string_type(prop_schema)
    elif json_type == 'integer':
        return int, None
    elif json_type == 'number':
        return float, None
    elif json_type == 'boolean':
        return bool, None
    elif json_type == 'array':
        return _map_array_type(prop_schema), None
    elif json_type == 'object':
        return dict, None
    else:
        return typing.Any, None


def apply_blueprints[ModelType: pydantic.BaseModel](
    model: type[ModelType], blueprints: list[models.Blueprint]
) -> type[ModelType]:
    kwargs: dict[str, typing.Any] = {}

    # Add fields from blueprints
    for blueprint in blueprints:
        if blueprint.json_schema.properties:
            for (
                prop_name,
                prop_schema,
            ) in blueprint.json_schema.properties.items():
                # Determine if field is required
                is_required = (
                    blueprint.json_schema.required is not None
                    and prop_name in blueprint.json_schema.required
                )

                # Map JSON Schema type to Python type. Enum
                # detection lives in ``_map_string_type``; the
                # returned ``enum_values`` drives the validator
                # wrapping below.
                field_type: typing.Any
                enum_values: list[str] | None
                field_type, enum_values = _map_schema_type_to_python(
                    prop_schema
                )
                field_type = _with_checks(field_type, prop_schema)

                # Wrap enum string fields with a case-coercing
                # BeforeValidator so that incoming values are
                # matched case-insensitively against the
                # blueprint-defined enum values.
                if enum_values is not None:
                    field_type = operator.getitem(
                        typing.Annotated,
                        (
                            field_type,
                            pydantic.BeforeValidator(
                                _coerce_enum_case(enum_values)
                            ),
                        ),
                    )

                # Get metadata from schema
                schema_default = getattr(prop_schema, 'default', None)
                description = getattr(prop_schema, 'description', None)

                # Determine the field default
                if schema_default is not None:
                    default: typing.Any = schema_default
                elif not is_required:
                    field_type = field_type | None
                    default = None
                else:
                    default = ...

                # Create field with metadata if available
                if description or schema_default is not None:
                    field_info_obj = pydantic.Field(
                        default=default, description=description
                    )
                    kwargs[prop_name] = (field_type, field_info_obj)
                else:
                    kwargs[prop_name] = (field_type, default)

    return pydantic.create_model(model.__name__, __base__=model, **kwargs)


def matches_filter(
    blueprint: models.Blueprint,
    context: dict[str, str | list[str]] | None,
) -> bool:
    """Check if a blueprint's filter matches the given context.

    Filter semantics:
    - ``None`` filter (or empty lists) matches everything.
    - Each non-empty filter field must have a corresponding
      context value that appears in the filter's list.
    - All non-empty filter fields must match (AND).

    A context value may be a list (the types of a multi-type project,
    the labels of a ticket). A match occurs when any of its values
    appear in the blueprint's filter list.

    """
    bp_filter = blueprint.filter
    if bp_filter is None:
        return True
    for field in type(bp_filter).model_fields:
        allowed: list[str] = getattr(bp_filter, field)
        if not allowed:
            continue
        ctx_value = (context or {}).get(field)
        if ctx_value is None:
            return False
        # Support list values (multi-type): match if any
        # context value appears in the allowed list.
        if isinstance(ctx_value, list):
            if not any(v in allowed for v in ctx_value):
                return False
        elif ctx_value not in allowed:
            return False
    return True


async def matching_blueprints(
    database: graph.Graph,
    type_name: str,
    context: dict[str, str | list[str]] | None = None,
) -> list[models.Blueprint]:
    """Return the enabled node blueprints of ``type_name`` whose filter
    matches ``context``, by priority (see :func:`get_model`)."""
    found = await database.match(
        models.Blueprint,
        {'type': type_name, 'enabled': True},
        order_by='priority',
    )
    return [
        bp for bp in found if bp.kind == 'node' and matches_filter(bp, context)
    ]


async def get_model[ModelType: pydantic.BaseModel](
    database: graph.Graph,
    model: type[ModelType],
    context: dict[str, str | list[str]] | None = None,
) -> type[ModelType]:
    """Return a model class with matching blueprints applied.

    Parameters:
        model: The base Pydantic model class to extend.
        context: Optional filter context. When provided, only
            blueprints whose ``filter`` matches this context
            are applied.  Blueprints with no filter are always
            included.  Example::

                {'project_type': 'apis'}
                {'project_type': 'apis',
                 'environment': 'production'}

    """
    return apply_blueprints(
        model, await matching_blueprints(database, model.__name__, context)
    )


async def get_edge_model(
    database: graph.Graph,
    source: str,
    target: str,
    edge: str,
    context: dict[str, str | list[str]] | None = None,
) -> type[models.RelationshipEdge]:
    """Return an edge property model from relationship blueprints.

    Queries blueprints where ``kind='relationship'`` and
    ``source``/``target``/``edge`` match, filters by context,
    then dynamically builds a Pydantic model extending
    :class:`~imbi.common.models.RelationshipEdge`.

    Parameters:
        source: Source node label (e.g. ``'Project'``).
        target: Target node label (e.g. ``'Environment'``).
        edge: Relationship type (e.g. ``'DEPLOYED_IN'``).
        context: Optional filter context (same semantics
            as :func:`get_model`).

    """
    all_blueprints = await database.match(
        models.Blueprint,
        {
            'kind': 'relationship',
            'source': source,
            'target': target,
            'edge': edge,
            'enabled': True,
        },
        order_by='priority',
    )
    matched = [bp for bp in all_blueprints if matches_filter(bp, context)]
    edge_base = pydantic.create_model(
        f'{source}{edge.title().replace("_", "")}{target}Edge',
        __base__=models.RelationshipEdge,
    )
    return apply_blueprints(edge_base, matched)


def make_response_model[ModelType: pydantic.BaseModel](
    write_model: type[ModelType],
) -> type[ModelType]:
    """Create a response model from a write model.

    Adds ``relationships`` to the write model for use in API
    responses. The write model already has timestamps and
    blueprint fields; this adds the response-only enrichments.

    If the base model already declares a ``relationships`` field
    (e.g. :class:`Project`, which uses the typed
    :class:`ProjectRelationships`), it is kept as-is so the emitted
    OpenAPI schema matches the runtime shape.
    """
    fields: dict[str, typing.Any] = {}
    if 'relationships' not in write_model.model_fields:
        fields['relationships'] = (
            dict[str, models.RelationshipLink] | None,
            None,
        )
    return pydantic.create_model(
        f'{write_model.__name__}Response',
        __base__=write_model,
        **fields,
    )
