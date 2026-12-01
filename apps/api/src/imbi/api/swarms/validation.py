"""Validate a swarm definition (ADR 0029).

The one seam between imbi-api and the definition models of the engine
library (``imbi.swarm.models``). Every save and every activation calls
:func:`validate`.
"""

import typing

from imbi.swarm import validation as swarm_validation
from imbi.swarm.models import workflow

#: The largest file of a version, and the largest version, in bytes.
MAX_FILE_BYTES = 1024 * 1024
MAX_VERSION_BYTES = 10 * 1024 * 1024

#: The slug of a swarm.
SLUG_PATTERN = r'^[a-z0-9][a-z0-9-]*$'


class InvalidDefinition(ValueError):
    """The definition is not valid. ``errors`` says why."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__('; '.join(errors))
        self.errors = errors


def validate(
    definition: dict[str, typing.Any], allowed_marketplaces: list[str]
) -> dict[str, typing.Any]:
    """Return the definition, as given, after validation with the engine
    models (:func:`imbi.swarm.validation.validate`).

    ``definition`` is the parsed ``workflow.toml``. A marketplace that is
    not in ``allowed_marketplaces`` and an ``mcp_servers`` section are
    refused (D16).

    Raises:
        InvalidDefinition: The definition is not valid.

    """
    result = swarm_validation.validate(definition, set(allowed_marketplaces))
    if isinstance(result, list):
        raise InvalidDefinition(result)
    return definition


def pushes_default_branch(definition: dict[str, typing.Any]) -> bool:
    """Whether the definition clones and pushes with no pull request,
    to the default branch (D6)."""
    git: typing.Any = definition.get('git') or {}
    github: typing.Any = definition.get('github') or {}
    return bool(git.get('clone', True)) and not github.get(
        'create_pull_request', True
    )


def enabled_plugins(
    definition: dict[str, typing.Any],
) -> list[tuple[str, str]]:
    """Return ``(marketplace, plugin)`` for each enabled plugin of a
    valid definition."""
    plugins = workflow.WorkflowConfiguration.model_validate(definition).plugins
    return [
        (marketplace, plugin)
        for spec, on in plugins.enabled_plugins.items()
        if on
        for plugin, _, marketplace in [spec.rpartition('@')]
        if plugin and marketplace
    ]
