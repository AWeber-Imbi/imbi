"""Validate a swarm definition (ADR 0029).

The one seam between imbi-api and the definition models of the engine
library (``imbi.swarm.models``). Every save and every activation calls
:func:`validate`.
"""

import functools
import re
import typing
from collections import abc

import pydantic
import tomli_w

from imbi.swarm import validation as swarm_validation
from imbi.swarm.models import workflow

#: The largest file of a version, and the largest version, in bytes.
MAX_FILE_BYTES = 1024 * 1024
MAX_VERSION_BYTES = 10 * 1024 * 1024

#: The slug of a swarm or a source.
SLUG_PATTERN = r'^[a-z0-9][a-z0-9-]*$'


def slug(name: str) -> str:
    """The slug of a name, as the CLI makes it of a directory name: in
    lower case, with ``_`` changed to ``-``."""
    return name.lower().replace('_', '-')


#: Slugs that are routes (``schema``, ``runs``) or a page of the UI
#: (``new``, the editor).
RESERVED_SLUGS = frozenset({'new', 'runs', 'schema'})


def check_slug(value: str) -> bool:
    """Whether ``value`` is a valid slug that is not reserved."""
    return (
        re.fullmatch(SLUG_PATTERN, value) is not None
        and value not in RESERVED_SLUGS
    )


class InvalidDefinition(ValueError):
    """The definition is not valid. ``errors`` says why."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__('; '.join(errors))
        self.errors = errors


def validate(
    definition: dict[str, typing.Any],
    allowed_marketplaces: list[str],
    files: abc.Collection[str],
) -> dict[str, typing.Any]:
    """Return the normalized definition (the JSON of the engine model,
    :func:`imbi.swarm.validation.validate`). Store it, not the input, so
    what is checked is what runs.

    ``definition`` is the parsed ``workflow.toml``. Refused (D16): an
    ``mcp_servers`` section, a marketplace that is not in
    ``allowed_marketplaces``, and any plugin source of the definition
    itself: ``plugins.marketplaces`` (the runner takes each marketplace
    from the registry of the organization), ``plugins.local_plugins``,
    and an ``enabled_plugins`` key with no ``@marketplace``. Also
    refused: a prompt of a ``claude`` action that is not a path in
    ``files``, the paths of the other files of the version.

    Raises:
        InvalidDefinition: The definition is not valid.

    """
    result = swarm_validation.validate(
        definition, set(allowed_marketplaces), files
    )
    if isinstance(result, list):
        raise InvalidDefinition(result)
    plugins = result.plugins
    errors = [
        f'plugins.marketplaces.{name}: a definition cannot declare a '
        'marketplace source; use a marketplace of the organization'
        for name in plugins.marketplaces
    ]
    if plugins.local_plugins:
        errors.append('plugins.local_plugins: not supported')
    errors.extend(
        f'plugins.enabled_plugins.{spec}: name the marketplace '
        '(plugin@marketplace)'
        for spec in plugins.enabled_plugins
        if not all(spec.rpartition('@')[::2])
    )
    normalized = result.model_dump(mode='json')
    # TOML has no null and an array cannot leave an item out, so the
    # export could not write these args.
    errors.extend(
        f'actions.{index}.args: null has no TOML form'
        for index, action in enumerate(normalized.get('actions') or [])
        if action.get('type') == 'callable'
        and _has_none(action.get('args') or [])
    )
    if errors:
        raise InvalidDefinition(errors)
    return normalized


def _stored(
    definition: dict[str, typing.Any],
) -> workflow.WorkflowConfiguration | None:
    """Return the model of a stored definition, or ``None`` when the
    models of today refuse it (for example, a version with a ``jira``
    action). A read must not fail on such a version: the editor must
    open it, so that a person can remove the action. A save, a sync,
    and an activation call :func:`validate`, which refuses it."""
    try:
        return workflow.WorkflowConfiguration.model_validate(definition)
    except pydantic.ValidationError:
        return None


def pushes_default_branch(definition: dict[str, typing.Any]) -> bool:
    """Whether the definition clones and pushes with no pull request,
    to the default branch (D6). ``False`` for a definition that is not
    valid."""
    config = _stored(definition)
    return bool(
        config and config.git.clone and not config.github.create_pull_request
    )


def has_followup(definition: dict[str, typing.Any]) -> bool:
    """Whether the definition has an action in the followup stage.
    ``False`` for a definition that is not valid."""
    config = _stored(definition)
    return config is not None and any(
        action.stage == workflow.WorkflowActionStage.followup
        for action in config.actions
    )


def enabled_plugins(
    definition: dict[str, typing.Any],
) -> list[tuple[str, str]]:
    """Return ``(marketplace, plugin)`` for each enabled plugin of a
    valid definition. Empty for a definition that is not valid."""
    config = _stored(definition)
    if config is None:
        return []
    return [
        (marketplace, plugin)
        for spec, on in config.plugins.enabled_plugins.items()
        if on
        for plugin, _, marketplace in [spec.rpartition('@')]
    ]


@functools.cache
def json_schema() -> dict[str, typing.Any]:
    """Return the JSON Schema of a definition, for the editor."""
    return swarm_validation.json_schema()


def to_toml(definition: dict[str, typing.Any]) -> str:
    """Return a definition as ``workflow.toml`` text. TOML has no null,
    so a key with no value is left out.

    Raises:
        TypeError, ValueError: A value has no TOML form.

    """
    return tomli_w.dumps(_without_none(definition))


def _has_none(value: typing.Any) -> bool:
    if value is None:
        return True
    if isinstance(value, dict):
        value = list(typing.cast(dict[str, typing.Any], value).values())
    if isinstance(value, list):
        values = typing.cast('list[typing.Any]', value)  # type: ignore[redundant-cast]
        return any(_has_none(v) for v in values)
    return False


def _without_none(value: typing.Any) -> typing.Any:
    if isinstance(value, dict):
        items = typing.cast(dict[str, typing.Any], value).items()
        return {k: _without_none(v) for k, v in items if v is not None}
    if isinstance(value, list):
        values = typing.cast('list[typing.Any]', value)  # type: ignore[redundant-cast]
        return [_without_none(v) for v in values]
    return value
