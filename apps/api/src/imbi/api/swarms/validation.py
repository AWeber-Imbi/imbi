"""Validate a swarm definition (ADR 0029).

The one seam between imbi-api and the definition models of the engine
library (``imbi.swarm.models``). Every save and every activation calls
:func:`validate`.
"""

import typing

#: The largest file of a version, and the largest version, in bytes.
MAX_FILE_BYTES = 1024 * 1024
MAX_VERSION_BYTES = 10 * 1024 * 1024


class InvalidDefinition(ValueError):
    """The definition is not valid. ``errors`` says why."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__('; '.join(errors))
        self.errors = errors


def validate(
    definition: dict[str, typing.Any], allowed_marketplaces: list[str]
) -> dict[str, typing.Any]:
    """Return the definition after validation with the engine models.

    ``definition`` is the parsed ``workflow.toml``. A marketplace that is
    not in ``allowed_marketplaces`` and an ``mcp_servers`` section are
    refused (D16).

    Raises:
        InvalidDefinition: The definition is not valid.

    """
    # ponytail: stub until imbi.swarm.models (P1) lands; then call its
    # validate function here and return its JSON.
    errors: list[str] = []
    if not isinstance(definition.get('name'), str) or not definition['name']:
        errors.append('name: a non-empty string is required')
    if definition.get('mcp_servers'):
        errors.append('mcp_servers: not supported; a plugin can bring them')
    plugins: typing.Any = definition.get('plugins')
    marketplaces: typing.Any = (
        typing.cast(dict[str, typing.Any], plugins).get('marketplaces')
        if isinstance(plugins, dict)
        else None
    )
    names = (
        list(typing.cast(dict[str, typing.Any], marketplaces))
        if isinstance(marketplaces, dict)
        else []
    )
    for name in names:
        if name not in allowed_marketplaces:
            errors.append(
                f'plugins.marketplaces.{name}: not an allowed marketplace'
            )
    if errors:
        raise InvalidDefinition(errors)
    return definition


def pushes_default_branch(definition: dict[str, typing.Any]) -> bool:
    """Whether the definition clones and pushes with no pull request,
    to the default branch (D6)."""
    git: typing.Any = definition.get('git') or {}
    github: typing.Any = definition.get('github') or {}
    return bool(git.get('clone', True)) and not github.get(
        'create_pull_request', True
    )
