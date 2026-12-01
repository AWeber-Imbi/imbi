"""Validation of a parsed ``workflow.toml`` for imbi-api and the editor.

This module needs only the definition models, so it imports no engine
dependency.
"""

from __future__ import annotations

import typing

import pydantic

from imbi.swarm.models import workflow

if typing.TYPE_CHECKING:
    import collections.abc


def validate(
    data: dict[str, typing.Any], allowed_marketplaces: collections.abc.Set[str]
) -> workflow.WorkflowConfiguration | list[str]:
    """Validate a parsed ``workflow.toml``.

    Returns the model, or a list of error messages. The model refuses
    the ``mcp_servers`` section. This function also refuses a plugin
    marketplace that is not in ``allowed_marketplaces`` (ADR 0029, D16).
    """
    try:
        configuration = workflow.WorkflowConfiguration.model_validate(data)
    except pydantic.ValidationError as error:
        return [
            f'{".".join(str(part) for part in item["loc"]) or "<root>"}: '
            f'{item["msg"]}'
            for item in error.errors()
        ]
    plugins = configuration.plugins
    marketplaces = set(plugins.marketplaces) | {
        spec.rpartition('@')[2]
        for spec in plugins.enabled_plugins
        if '@' in spec
    }
    return [
        f'plugins: marketplace {name!r} is not allowed in this organization'
        for name in sorted(marketplaces - allowed_marketplaces)
    ] or configuration


def json_schema() -> dict[str, typing.Any]:
    """Return the JSON Schema of ``WorkflowConfiguration``."""
    return workflow.WorkflowConfiguration.model_json_schema()
